#!/usr/bin/env python3
# -*-coding:utf-8-*-

# SPDX-FileCopyrightText: 2021-2025 Espressif Systems (Shanghai) CO LTD
# SPDX-License-Identifier: Apache-2.0
#

# WARNING: we don't check for Python build-time dependencies until
# check_environment() function below. If possible, avoid importing
# any external libraries here - put in external script, or import in
# their specific function instead.

import sys
import csv
import json
import re
import os
import argparse
import pandas as pd
import numpy as np

import serial
from serial.tools import list_ports
from os import path
from os import mkdir
from io import StringIO

from PyQt5.Qt import *
from pyqtgraph import PlotWidget
from PyQt5 import QtCore
import pyqtgraph as pq

from PyQt5.QtCore import QDate, QDate, QTime, QDateTime

import threading
import base64
import time
from queue import Empty
from acquisition_quality import (ConnectionIdentity, acquisition_defaults, preflight_error, offer_preview)
from datetime import datetime
from multiprocessing import Process, Queue

from PyQt5.QtWidgets import QApplication, QMainWindow, QMessageBox
from ui_i18n import LocalizedMessageBox as QMessageBox, LocalizedFileDialog as QFileDialog
from PyQt5.QtGui import QFontDatabase
# from PyQt5.QtChart import QChart, QLineSeries,QValueAxis
from esp_csi_tool_gui import Ui_MainWindow

from scipy import signal
import signal as signal_key
import socket
import hashlib
from pathlib import Path

from experiment_capture import (
    ExperimentLedger, load_experiment_config, normalize_mac, session_baseline_status,
    session_reference_status,
    sha256_file, validate_action_label,
)
from capture_plan import CapturePlan, PlanItem, build_plan, save_plan
from gain_experiment import GainRecorder, automatic_gain_ready


CSI_SAMPLE_RATE = 100
CSI_DISPLAY_INTERVAL_MS = 100
CSI_DISPLAY_MAX_POINTS = 250


def redact_console_password(text: str) -> str:
    """Hide console passwords, including escaped quotes and truncated lines."""
    return re.sub(r'(--password(?:\s+|=))(?:"(?:\\.|[^"\\])*(?:"|$)|\S+)',
                  r'\1[redacted]', text)


def resolve_data_root(value='data', working_directory=None):
    """Resolve portable roots from the current working directory.

    Relative values move with the project. A stale absolute path copied from
    another computer falls back to the current working directory's data folder.
    """
    base = Path(working_directory or Path.cwd()).resolve()
    raw_value = str(value or 'data').strip() or 'data'
    candidate = Path(raw_value).expanduser()
    if not candidate.is_absolute():
        return str((base / candidate).resolve())
    try:
        if candidate.exists():
            return str(candidate.resolve())
    except OSError:
        pass
    return str((base / 'data').resolve())


def session_identity_metadata(session_id, receiver_id, router_id, sender_id=''):
    """Derive session-bound identifiers from the operator-entered labels."""
    peer_id = str(sender_id or router_id).strip()
    receiver_id = str(receiver_id).strip()
    return {
        'transmitter_experiment_id': session_id,
        'device_pair_id': f'{receiver_id}__{peer_id}' if receiver_id and peer_id else '',
        'calibration_id': f'{session_id}-CAL01',
        'trial_id_prefix': f'{session_id}-',
    }


def collector_identity_metadata():
    root = Path(__file__).resolve().parent
    modules = {p.name: sha256_file(p) for p in sorted(root.glob('*.py')) if not p.name.startswith('test_')}
    identity = {'collector_sha256': sha256_file(Path(__file__).resolve()),
            'collector_bundle_sha256': hashlib.sha256(json.dumps(modules, sort_keys=True).encode()).hexdigest(),
            'collector_module_hashes': modules}
    release_file = root / 'config' / 'release_identity.json'
    if release_file.exists():
        identity['expected_release_identity'] = json.loads(release_file.read_text(encoding='utf-8'))
    return identity


class SerialConnectionController:
    """Own the serial worker lifecycle while keeping the GUI queues stable."""

    def __init__(self, queue_read, queue_write, csi_output_type, experiment_config, data_root):
        self.queue_read = queue_read
        self.queue_write = queue_write
        self.csi_output_type = csi_output_type
        self.experiment_config = experiment_config
        self.data_root = data_root
        self.process = None
        self.port = ''

    def is_connected(self):
        return self.process is not None and self.process.is_alive()

    def set_experiment_context(self, experiment_config, data_root):
        self.experiment_config = experiment_config
        self.data_root = str(data_root)
        if self.is_connected():
            self.queue_write.put({
                'type': 'activate_experiment',
                'experiment_config': experiment_config,
                'data_root': str(data_root),
            })

    def start(self, port):
        port = str(port or '').strip()
        if not port:
            return False
        if self.is_connected():
            return True
        try:
            probe = serial.Serial(port=port, baudrate=2000000, timeout=0)
            probe.close()
        except Exception as exc:
            self.queue_read.put(pd.Series(
                index=['type', 'tag', 'timestamp', 'data'],
                data=['LOG_DATA', 'E', '串口', f'无法打开串口 {port}：{exc}']))
            return False
        self.port = port
        self.process = Process(
            target=serial_handle,
            args=(self.queue_read, self.queue_write, port,
                  self.experiment_config, self.data_root),
        )
        self.process.start()
        return True

    def stop(self):
        process = self.process
        if process is None:
            return
        if process.is_alive():
            self.queue_write.put('exit')
            process.join(timeout=5)
        if process.is_alive():
            print('WARNING: serial worker did not stop within 5 seconds; terminating it')
            process.terminate()
            process.join(timeout=2)
        self.process = None

    def discard_pending_commands(self):
        while True:
            try:
                self.queue_write.get_nowait()
            except Exception:
                break

# Remove invalid subcarriers
# secondary channel : below, HT, 40 MHz, non STBC, v, HT-LTF: 0~63, -64~-1, 384
CSI_VAID_SUBCARRIER_INTERVAL = 5
csi_vaid_subcarrier_index = []
csi_vaid_subcarrier_color = []
color_step = 255 // (28 // CSI_VAID_SUBCARRIER_INTERVAL + 1)

# LLTF: 52
# 26  red
csi_vaid_subcarrier_index += [i for i in range(
    0, 26, CSI_VAID_SUBCARRIER_INTERVAL)]
csi_vaid_subcarrier_color += [(i * color_step, 0, 0)
                              for i in range(1,  26 // CSI_VAID_SUBCARRIER_INTERVAL + 2)]
# 26  green
csi_vaid_subcarrier_index += [i for i in range(
    26, 52, CSI_VAID_SUBCARRIER_INTERVAL)]
csi_vaid_subcarrier_color += [(0, i * color_step, 0)
                              for i in range(1,  26 // CSI_VAID_SUBCARRIER_INTERVAL + 2)]

DEVICE_INFO_COLUMNS_NAMES = ['type', 'timestamp', 'compile_time', 'chip_name', 'chip_revision',
                             'app_revision', 'idf_revision', 'total_heap', 'free_heap', 'router_ssid', 'ip', 'port',
                             'receiver_mac', 'capture_protocol']
SYSTEM_TELEMETRY_COLUMNS_NAMES = ['type', 'device_uptime_ms', 'csi_received', 'queue_drops',
                                  'queue_depth', 'queue_high_water', 'free_heap', 'minimum_free_heap',
                                  'send_interval_ms', 'send_mode', 'research_rx_valid',
                                  'research_rx_crc_errors', 'research_rx_other_errors',
                                  'research_rx_seq_gaps', 'research_rx_bytes', 'research_rx_last_seq',
                                  'research_rx_experiment_hash', 'null_tx_count',
                                  'null_tx_error_count', 'null_ack_or_response_count',
                                  'wifi_connected']
g_device_info_series = None

CSI_DATA_INDEX = 500  # buffer size
CSI_DATA_COLUMNS = len(csi_vaid_subcarrier_index)
CSI_DATA_COLUMNS_NAMES = ['type', 'seq', 'timestamp', 'taget_seq', 'taget', 'mac', 'rssi', 'rate', 'sig_mode', 'mcs',
                          'cwb', 'smoothing', 'not_sounding', 'aggregation', 'stbc', 'fec_coding','sgi', 'noise_floor',
                          'ampdu_cnt', 'channel_primary', 'channel_secondary', 'local_timestamp', 'ant', 'sig_len',
                          'rx_state', 'agc_gain', 'fft_gain', 'rx_seq', 'len', 'first_word_invalid', 'data']
ACTION_LABELS = [
    ('unknown', '未选择', 'Not selected'),
    ('none', '无人环境', 'Empty room'),
    ('static', '站立静止', 'Standing still'),
    ('walk_slow', '慢走', 'Slow walking'),
    ('walk_fast', '快走', 'Fast walking'),
    ('sit down', '坐下', 'Sitting down'),
    ('stand up', '站起', 'Standing up'),
    ('bend', '弯腰', 'Bending'),
    ('pick_up', '拾取物品', 'Picking up an object'),
    ('lie_down', '主动躺下', 'Lying down intentionally'),
    ('turn', '转身', 'Turning'),
    ('fall_forward', '向前跌倒', 'Forward fall'),
    ('fall_backward', '向后跌倒', 'Backward fall'),
    ('fall_left', '向左侧跌倒', 'Left-side fall'),
    ('fall_right', '向右侧跌倒', 'Right-side fall'),
]
COLLECTION_ITEMS = [
    ('unknown', 'unknown', 'activity', '未选择', 'Not selected'),
    ('empty_room_reference', 'none', 'empty_room_reference',
     '空房参考（无人环境）', 'Empty-room reference'),
    ('activity_none', 'none', 'activity', '空房正式试次（无人）', 'Empty-room activity (no person)'),
    ('activity_static', 'static', 'activity', '站立静止动作', 'Standing-still activity'),
    ('activity_walk_slow', 'walk_slow', 'activity', '慢走', 'Slow walking'),
    ('activity_walk_fast', 'walk_fast', 'activity', '快走', 'Fast walking'),
    ('activity_sit_down', 'sit down', 'activity', '坐下', 'Sitting down'),
    ('activity_stand_up', 'stand up', 'activity', '站起', 'Standing up'),
    ('activity_bend', 'bend', 'activity', '弯腰', 'Bending'),
    ('activity_pick_up', 'pick_up', 'activity', '拾取物品', 'Picking up an object'),
    ('activity_lie_down', 'lie_down', 'activity', '主动躺下', 'Lying down intentionally'),
    ('activity_turn', 'turn', 'activity', '转身', 'Turning'),
    ('activity_fall_forward', 'fall_forward', 'activity', '向前跌倒', 'Forward fall'),
    ('activity_fall_backward', 'fall_backward', 'activity', '向后跌倒', 'Backward fall'),
    ('activity_fall_left', 'fall_left', 'activity', '向左侧跌倒', 'Left-side fall'),
    ('activity_fall_right', 'fall_right', 'activity', '向右侧跌倒', 'Right-side fall'),
]


def collection_item_key(action, calibration_role):
    """Return the unified UI item for a stored action/role pair."""
    action = str(action or 'unknown')
    calibration_role = str(calibration_role or 'activity')
    for key, item_action, item_role, _, _ in COLLECTION_ITEMS:
        if item_action == action and item_role == calibration_role:
            return key
    for key, item_action, _, _, _ in COLLECTION_ITEMS:
        if item_action == action:
            return key
    return 'unknown'


STATISTICS_MODES = [('minute', '分钟'), ('hour', '小时'), ('day', '天')]
COMMAND_OPTIONS = [
    ('', '无'),
    ('restart', '重启设备'),
    ('radar --output LLFT', '设置雷达输出 LLFT'),
    ('version', '查看版本'),
    ('wifi_config --info', '查看 Wi-Fi 信息'),
    ('wifi_scan', '扫描 Wi-Fi'),
    ('ping --abort', '停止 Ping'),
]
COMMAND_LABELS_EN = [
    'None', 'Restart device', 'Set radar output to LLFT', 'Show version',
    'Show Wi-Fi information', 'Scan Wi-Fi', 'Stop ping'
]
DEVICE_INFO_LABELS_ZH = {
    'type': '类型', 'timestamp': '时间戳', 'compile_time': '编译时间',
    'chip_name': '芯片型号', 'chip_revision': '芯片版本', 'app_revision': '固件版本',
    'idf_revision': 'ESP-IDF 版本', 'total_heap': '总堆内存', 'free_heap': '可用堆内存',
    'router_ssid': '路由器 SSID', 'ip': 'IP 地址', 'port': '端口',
}
RADIO_HEADER_LABELS_ZH = {
    'seq': '序号', 'timestamp': '主机时间', 'taget_seq': '动作序号', 'taget': '动作',
    'mac': 'MAC 地址', 'rssi': 'RSSI', 'rate': '速率', 'sig_mode': '信号模式',
    'mcs': 'MCS', 'cwb': '信道带宽', 'smoothing': '平滑', 'not_sounding': '非探测帧',
    'aggregation': '聚合方式', 'stbc': 'STBC', 'fec_coding': 'FEC 编码', 'sgi': '保护间隔',
    'noise_floor': '噪声底', 'ampdu_cnt': 'AMPDU 计数', 'channel_primary': '主信道',
    'channel_secondary': '次信道', 'local_timestamp': '设备时间戳', 'ant': '天线',
    'sig_len': '信号长度', 'rx_state': '接收状态', 'agc_gain': 'AGC 增益',
    'fft_gain': 'FFT 增益', 'len': 'CSI 长度', 'first_word_invalid': '首字无效',
}
RADAR_DATA_COLUMNS_NAMES = ['type', 'seq', 'timestamp',
                            'waveform_wander', 'wander_average', 'waveform_wander_threshold', 'someone_status',
                            'waveform_jitter', 'jitter_midean', 'waveform_jitter_threshold', 'move_status']

g_csi_amplitude_array = np.zeros(
    [CSI_DATA_INDEX, CSI_DATA_COLUMNS], dtype=np.float32)
g_rssi_array = np.zeros(CSI_DATA_INDEX, dtype=np.int8)
g_csi_update_counter = 0
# 使用 object 类型以支持混合数据类型（字符串、数字、时间戳等）
g_radio_header_pd = pd.DataFrame(np.empty([10, len(
    CSI_DATA_COLUMNS_NAMES[1:-1])], dtype=object), columns=CSI_DATA_COLUMNS_NAMES[1:-1])

RADAR_STATUS_RECORD = ['room', 'human', 'spend_time', 'start_time', 'stop_time']
g_status_record_pd = pd.DataFrame(np.zeros(
    [20, len(RADAR_STATUS_RECORD)], dtype=np.str_), columns=RADAR_STATUS_RECORD)

RADAR_MOVE_RECORD = ['date', 'hour', 'minute', 'second', 'count']
g_move_record_pd = pd.DataFrame(columns=RADAR_MOVE_RECORD)

RADAR_DATA = ['status', 'threshold', 'value', 'max', 'min', 'mean', 'std']
g_radar_data_room_pd = pd.DataFrame(
    np.zeros([10, len(RADAR_DATA)], dtype=np.float32), columns=RADAR_DATA)
g_radar_data_human_pd = pd.DataFrame(
    np.zeros([10, len(RADAR_DATA)], dtype=np.float32), columns=RADAR_DATA)

g_current_time = QDateTime.currentDateTime()

RADAR_DATA_INDEX = 100  # buffer size

ROOM_STATUS_NAMES = ['none', 'someone']
HUMAN_STATUS_NAMES = ['static', 'move']
RADAR_WAVEFORM_NAMES = ['wander', 'jitter']
RADAR_targetS_NAMES = ['someone', 'move']
RADAR_targetS_LEN = len(RADAR_targetS_NAMES)
g_radar_eigenvalue_color = [(0, 0, 255), (0, 255, 0)]
g_radar_eigenvalue_threshold_color = [(255, 255, 0), (255, 0, 255)]
g_radar_eigenvalue_array = np.zeros(
    [RADAR_DATA_INDEX, RADAR_targetS_LEN], dtype=np.float32)
g_radar_eigenvalue_threshold_array = np.zeros(
    [RADAR_DATA_INDEX, RADAR_targetS_LEN], dtype=np.float32)
g_radar_status_array = np.zeros(
    [RADAR_DATA_INDEX, RADAR_targetS_LEN], dtype=np.int32)
g_evaluate_statistics_array = np.zeros(
    [RADAR_targetS_LEN, RADAR_targetS_LEN], dtype=np.int32)

g_display_raw_data = False
g_display_radar_model = True
g_display_eigenvalues_table = False

def base64_decode_bin(str_data):
    try:
        # 清理数据：移除换行符、回车符、空格等无效字符
        str_data = str(str_data).strip().replace('\n', '').replace('\r', '').replace(' ', '')

        # 如果数据包含日志信息（如 "->valid_len: 104"），只取 base64 部分
        # 使用更智能的方式检测日志信息：查找常见的日志模式
        # 例如：">valid_len", ": 104", "(120933)" 等
        log_patterns = [
            r'->valid_len',
            r':\s*\d+',  # 冒号后跟数字（如 ": 104"）
            r'\(\d+\)',  # 括号中的数字（如 "(120933)"）
            r'[DIWE]\s*\(',  # 日志级别（如 "I ("）
        ]

        # 查找日志模式的起始位置，只保留 base64 部分
        min_log_start = len(str_data)
        for pattern in log_patterns:
            import re
            match = re.search(pattern, str_data)
            if match:
                min_log_start = min(min_log_start, match.start())

        # 如果找到日志信息，只保留 base64 部分（至少保留一定长度，避免误判）
        if min_log_start < len(str_data) and min_log_start > 10:
            str_data = str_data[:min_log_start]

        # 如果数据长度不是4的倍数，尝试添加填充
        missing_padding = len(str_data) % 4
        if missing_padding:
            str_data += '=' * (4 - missing_padding)

        bin_data = base64.b64decode(str_data, validate=True)
    except Exception as e:
        print(f'Exception: {e}, data: {str_data[:100]}')
        # 解码失败时返回空列表，避免后续错误
        return []

    list_data = list(bin_data)

    for i in range(len(list_data)):
        if list_data[i] > 127:
            list_data[i] = list_data[i] - 256

    return list_data


def base64_encode_bin(list_data):
    for i in range(len(list_data)):
        if list_data[i] < 0:
            list_data[i] = 256 + list_data[i]
    # print(list_data)

    str_data = 'test'
    try:
        str_data = base64.b64encode(bytes(list_data)).decode('utf-8')
    except Exception as e:
        print(f'Exception: {e}, data: {list_data}')
    return str_data


def get_label(folder_path):
    parts = str.split(folder_path, os.path.sep)
    return parts[-1]


def evaluate_data_send(serial_queue_write, folder_path):
    label = get_label(folder_path)
    if label == 'train':
        command = f'radar --train_start'
        serial_queue_write.put(command)

    tcpCliSock = socket.socket()
    device_info_series = pd.read_csv('log/device_info.csv').iloc[-1]

    print(f"connect:{device_info_series['ip']},{device_info_series['port']}")
    tcpCliSock.connect((device_info_series['ip'], device_info_series['port']))

    file_name_list = sorted(os.listdir(folder_path))
    print(file_name_list)
    for file_name in file_name_list:
        file_path = folder_path + os.path.sep + file_name
        data_pd = pd.read_csv(file_path)
        for index, data_series in enumerate(data_pd.iloc):
            csi_raw_data = json.loads(data_series['data'])
            data_pd.loc[index, 'data'] = base64_encode_bin(csi_raw_data)
            temp_list = base64_decode_bin(data_pd.loc[index, 'data'])
            # print(f"temp_list: {temp_list}")
            data_str = ','.join(str(value)
                                for value in data_pd.loc[index]) + '\n'
            data_str = data_str.encode('utf-8')
            # print(f"data_str: {data_str}")
            tcpCliSock.send(data_str)

    tcpCliSock.close()
    time.sleep(1)

    if label == 'train':
        command = 'radar --train_stop'
        serial_queue_write.put(command)

    sys.exit(0)


class DataGraphicalWindow(QMainWindow, Ui_MainWindow):
    def __init__(self, serial_controller, csi_output_type='LLTF', experiment_config=None,
                 data_root='data', initial_port=None, parent=None):
        super(DataGraphicalWindow, self).__init__(parent)
        self.setupUi(self)
        self.link_state = {}
        self.wifi_state = 'disconnected'
        self.link_received_at = 0.0
        self.textBrowser_log.document().setMaximumBlockCount(500)
        if experiment_config:
            experiment_config = acquisition_defaults(experiment_config)
        self.pushButton_static_baseline = QPushButton(self.groupBox_18)
        self.pushButton_static_baseline.clicked.connect(self.start_static_baseline)
        self.pushButton_empty_room = QPushButton(self.groupBox_18)
        self.pushButton_empty_room.clicked.connect(self.start_empty_room_reference)
        self.pushButton_new_experiment = QPushButton(self.groupBox_18)
        self.pushButton_load_experiment = QPushButton(self.groupBox_18)
        self.pushButton_save_experiment = QPushButton(self.groupBox_18)
        self.pushButton_choose_data_root = QPushButton(self.groupBox_18)
        self.lineEdit_data_root = QLineEdit(self.groupBox_18)
        self.lineEdit_data_root.setReadOnly(True)
        for button, handler in (
            (self.pushButton_new_experiment, self.new_experiment_config),
            (self.pushButton_load_experiment, self.load_experiment_config_dialog),
            (self.pushButton_save_experiment, self.save_experiment_config_dialog),
            (self.pushButton_choose_data_root, self.choose_data_root),
        ):
            button.clicked.connect(handler)
        self.csi_output_type = csi_output_type
        self.experiment_config = experiment_config
        self.data_root = data_root
        # Layout helpers translate labels during construction, before the
        # persisted GUI language is loaded below.
        self.language = 'en'
        self._setup_wifi_selector()
        self._arrange_collection_metadata()
        self._arrange_collection_controls()
        self._arrange_radar_controls()
        self._detach_collection_panel()
        self._arrange_display_panels()
        self._configure_connection_inputs()
        config_dir = Path(__file__).resolve().parent / 'config'
        self.gui_config_path = config_dir / 'gui_config.json'
        try:
            self.gui_config = json.loads(self.gui_config_path.read_text(encoding='utf-8'))
        except Exception:
            example_path = config_dir / 'gui_config.example.json'
            try:
                self.gui_config = json.loads(example_path.read_text(encoding='utf-8'))
            except Exception:
                self.gui_config = {}
            self.gui_config_path.parent.mkdir(parents=True, exist_ok=True)
            self.gui_config_path.write_text(
                json.dumps(self.gui_config, ensure_ascii=False, indent=2), encoding='utf-8'
            )
        self.language = self.gui_config.get('language', 'en')
        if experiment_config is not None:
            # An explicit CLI root is authoritative even if the folder is new.
            self.data_root = str(data_root)
        else:
            configured_data_root = self.gui_config.get('data_root', data_root)
            self.data_root = resolve_data_root(configured_data_root)
        config_source = (experiment_config or {}).get('config_source')
        self.experiment_config_path = Path(config_source) if config_source else None
        self.lineEdit_data_root.setText(str(Path(self.data_root).resolve()))
        self.serial_controller = serial_controller
        self.serial_queue_write = serial_controller.queue_write
        self._initial_serial_port = initial_port or self.gui_config.get('serial_port', '')
        for index, (command, label) in enumerate(COMMAND_OPTIONS):
            self.comboBox_command.setItemText(index, label)
            self.comboBox_command.setItemData(index, command)
        for index, (mode, label) in enumerate(STATISTICS_MODES):
            self.comboBox_statistics_mode.setItemText(index, label)
            self.comboBox_statistics_mode.setItemData(index, mode)
        self.comboBox_collect_target.clear()
        for key, action, role, label_zh, _ in COLLECTION_ITEMS:
            self.comboBox_collect_target.addItem(label_zh, key)
            index = self.comboBox_collect_target.count() - 1
            self.comboBox_collect_target.setItemData(index, action, Qt.UserRole + 1)
            self.comboBox_collect_target.setItemData(index, role, Qt.UserRole + 2)
        participant_id = ''
        session_id = ''
        room_id = ''
        receiver_id = ''
        target_mac = ''
        router_id = ''
        sender_id = ''
        if self.experiment_config:
            participant_id = str(self.experiment_config.get('participant_id', ''))
            session_id = str(self.experiment_config.get('session_id', ''))
            room_id = str(self.experiment_config.get('room_id', ''))
            receiver_id = str(self.experiment_config.get('receiver_id', ''))
            target_mac = str(self.experiment_config.get('target_mac', ''))
            router_id = str(self.experiment_config.get('router_id', ''))
            sender_id = str(self.experiment_config.get('sender_id', ''))
            self.setWindowTitle(
                f"ESP CSI 研究采集 - {self.experiment_config['session_id']} - "
                f"{participant_id} - {room_id} - {receiver_id}"
            )
            self.pushButton_collect_clean.setEnabled(False)
            self.pushButton_collect_clean.setToolTip(
                "研究采集模式下禁用清空功能，以保护会话清单和已完成记录。"
            )
        self.lineEdit_participant_id.setText(participant_id)
        self.lineEdit_session_id.setText(session_id)
        self.lineEdit_room_id.setText(room_id)
        self.lineEdit_receiver_id.setText(receiver_id)
        self.lineEdit_target_mac.setText(target_mac)
        self.lineEdit_router_id.setText(router_id)
        self.lineEdit_sender_id.setText(sender_id)
        configured_distance = (self.experiment_config or {}).get(
            'distance_m', self.gui_config.get('distance_m', 0.0))
        try:
            self.doubleSpinBox_tx_rx_distance.setValue(max(0.0, float(configured_distance)))
        except (TypeError, ValueError):
            self.doubleSpinBox_tx_rx_distance.setValue(0.0)
        self.lineEdit_participant_id.setAccessibleName('人员标签 participant_id')
        self.lineEdit_room_id.setAccessibleName('地点标签 room_id')
        self.lineEdit_receiver_id.setAccessibleName('设备标签 receiver_id')
        self.lineEdit_session_id.setAccessibleName('会话标签 session_id')
        self.lineEdit_target_mac.setAccessibleName('目标发送 MAC target_mac')
        self.lineEdit_router_id.setAccessibleName('路由器标签 router_id')
        self.lineEdit_sender_id.setAccessibleName('发送端标签 sender_id')
        self.comboBox_send_mode.setAccessibleName('CSI trigger mode')
        id_validator = QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        self.lineEdit_participant_id.setValidator(id_validator)
        self.lineEdit_room_id.setValidator(
            QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        )
        self.lineEdit_receiver_id.setValidator(
            QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        )
        self.lineEdit_router_id.setValidator(
            QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        )
        self.lineEdit_sender_id.setValidator(
            QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        )
        self.lineEdit_target_mac.setValidator(
            QRegExpValidator(QRegExp(r'(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}'), self)
        )
        self.lineEdit_session_id.setValidator(
            QRegExpValidator(QRegExp(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'), self)
        )
        self.lineEdit_participant_id.setStyleSheet(
            'QLineEdit { background-color: #eaf3ff; border: 1px solid #4f8edc; '
            'border-radius: 4px; padding: 4px 8px; font-weight: 600; }'
        )
        self.lineEdit_room_id.setStyleSheet(
            'QLineEdit { background-color: #eef9ed; border: 1px solid #5a9f59; '
            'border-radius: 4px; padding: 4px 8px; font-weight: 600; }'
        )
        self.lineEdit_receiver_id.setStyleSheet(
            'QLineEdit { background-color: #fff6e5; border: 1px solid #d59b35; '
            'border-radius: 4px; padding: 4px 8px; font-weight: 600; }'
        )
        self.refresh_serial_ports()
        self.label_complex_csi = QLabel(self.groupBox_18)
        self.checkBox_complex_csi = QCheckBox(self.groupBox_18)
        self.checkBox_complex_csi.setChecked(bool(
            (self.experiment_config or {}).get('complex_csi_enabled',
                self.gui_config.get('complex_csi_enabled', True))))
        # Keep identity/location on their own row.  The physics controls have
        # longer bilingual labels and were too compressed at 1366x768 when
        # appended to the metadata row.
        self.horizontalLayout_physics_csi = QHBoxLayout()
        self.horizontalLayout_physics_csi.setSpacing(10)
        self.horizontalLayout_physics_csi.addWidget(self.label_complex_csi)
        self.horizontalLayout_physics_csi.addWidget(self.checkBox_complex_csi)
        self.label_baseline_status = QLabel(self.groupBox_18)
        self.label_baseline_status.setWordWrap(True)
        self.label_empty_room_status = QLabel(self.groupBox_18)
        self.label_empty_room_status.setWordWrap(True)
        self.horizontalLayout_physics_csi.addStretch(1)
        self.verticalLayout_3.insertLayout(1, self.horizontalLayout_physics_csi)
        self.verticalLayout_3.insertWidget(2, self.label_baseline_status)
        self.verticalLayout_3.insertWidget(3, self.label_empty_room_status)
        self.groupBox_18.setMinimumHeight(350)
        self._arrange_experiment_controls()
        from research_ui import arrange_collection, install_localization
        arrange_collection(self)
        install_localization(self)
        self.refresh_baseline_status()
        self.collect_overlay = QFrame(self.centralwidget)
        self.collect_overlay.setObjectName('collect_overlay')
        self.collect_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        overlay_layout = QVBoxLayout(self.collect_overlay)
        overlay_layout.setContentsMargins(28, 24, 28, 24)
        self.collect_overlay_label = QLabel(self.collect_overlay)
        self.collect_overlay_label.setAlignment(Qt.AlignCenter)
        self.collect_overlay_label.setWordWrap(True)
        overlay_layout.addWidget(self.collect_overlay_label)
        self.collect_overlay.hide()
        self.collect_overlay_state = None
        global g_display_raw_data
        global g_display_radar_model
        global display_eigenvalues_table

        gui_config = self.gui_config
        if gui_config:
            # print(f"gui_config: {gui_config}")
            if len(gui_config.get('router_ssid', '')) > 0:
                self.lineEdit_router_ssid.setText(gui_config['router_ssid'])
            self.checkBox_remember_password.setChecked(bool(gui_config.get('remember_password', False)))
            if self.checkBox_remember_password.isChecked() and len(gui_config.get('router_password', '')) >= 8:
                self.lineEdit_router_password.setText(
                    gui_config['router_password'])
            if not self.experiment_config:
                self.lineEdit_participant_id.setText(gui_config.get('participant_id', ''))
                self.lineEdit_session_id.setText(gui_config.get('session_id', ''))
                self.lineEdit_room_id.setText(gui_config.get('room_id', ''))
                self.lineEdit_receiver_id.setText(gui_config.get('receiver_id', ''))
                self.lineEdit_target_mac.setText(gui_config.get('target_mac', ''))
                self.lineEdit_router_id.setText(gui_config.get('router_id', ''))
                self.lineEdit_sender_id.setText(gui_config.get('sender_id', ''))

            g_display_raw_data = gui_config.get('display_raw_data', True)
            if g_display_raw_data:
                self.checkBox_raw_data.setChecked(True)
            else:
                self.checkBox_raw_data.setChecked(False)

            # Radar is visible on a fresh installation and can be hidden from
            # the top-level display checkbox without affecting Collection.
            g_display_radar_model = gui_config.get('display_radar_model', True)
            if g_display_radar_model:
                self.checkBox_radar_model.setChecked(True)
            else:
                self.checkBox_radar_model.setChecked(False)

            g_display_eigenvalues_table = gui_config.get('display_eigenvalues_table', False)
            if g_display_eigenvalues_table:
                self.checkBox_display_eigenvalues_table.setChecked(True)
            else:
                self.checkBox_display_eigenvalues_table.setChecked(False)

            if gui_config.get('router_auto_connect', False):
                self.checkBox_router_auto_connect.setChecked(True)
            else:
                self.checkBox_router_auto_connect.setChecked(False)
            saved_send_mode = gui_config.get('send_mode', 'router_ping')
            mode_index = self.comboBox_send_mode.findText(saved_send_mode)
            if mode_index >= 0:
                self.comboBox_send_mode.setCurrentIndex(mode_index)

        # An explicitly loaded session must override the previous GUI mode.
        if self.experiment_config:
            mode_index = self.comboBox_send_mode.findText(
                str(self.experiment_config.get('send_mode', 'router_ping')))
            if mode_index >= 0:
                self.comboBox_send_mode.setCurrentIndex(mode_index)

        saved_action = gui_config.get('collect_action', 'none')
        saved_role = (self.experiment_config or {}).get(
            'calibration_role', gui_config.get('calibration_role', 'activity'))
        saved_item = gui_config.get(
            'collection_item', collection_item_key(saved_action, saved_role))
        saved_item_index = self.comboBox_collect_target.findData(saved_item)
        if saved_item_index < 0:
            saved_item_index = self.comboBox_collect_target.findData(
                collection_item_key(saved_action, saved_role))
        if saved_item_index >= 0:
            self.comboBox_collect_target.setCurrentIndex(saved_item_index)
        empty_room_index = self.comboBox_collect_target.findData('empty_room_reference')
        if empty_room_index >= 0:
            self.comboBox_collect_target.setItemText(
                empty_room_index, self.tr_text('空房参考（无人环境）', 'Empty-room reference (no person)'))
        self.timeEdit_collect_delay.setValue(max(0, int(gui_config.get('collect_wait_seconds', 3))))
        self.spinBox_collect_duration.setValue(max(1, int(gui_config.get('collect_duration_seconds', 3))))
        self.spinBox_collect_number.setValue(max(1, int(gui_config.get('collect_number', 1))))
        language_index = 1 if self.language == 'en' else 0
        self.comboBox_language.setCurrentIndex(language_index)
        self.comboBox_language.currentIndexChanged.connect(self.change_language)

        for plot in (self.graphicsView_subcarrier, self.graphicsView_rssi):
            view = plot.getViewBox()
            view.setDefaultPadding(0.02)
            view.enableAutoRange()
        self.graphicsView_subcarrier.addLegend()

        self.curve_subcarrier = []
        for i in range(CSI_DATA_COLUMNS):
            curve = self.graphicsView_subcarrier.plot(
                name=str(i), pen=csi_vaid_subcarrier_color[i])
            self.curve_subcarrier.append(curve)

        self.curve_rssi = self.graphicsView_rssi.plot(name='rssi', pen=(255, 255, 255))

        self.wave_filtering_flag = self.checkBox_wave_filtering.isChecked()
        self._filter_coefficients = signal.butter(
            8, 20 / (CSI_SAMPLE_RATE / 2), 'lowpass')
        self._preview_start_counter = g_csi_update_counter
        self._last_csi_update_counter = -1
        self.checkBox_wave_filtering.released.connect(
            self.show_curve_subcarrier_filter)
        # self.graphicsView_rssi.setYRange(-10, -65)
        self.checkBox_router_auto_connect.released.connect(
            self.show_router_auto_connect)
        self.checkBox_remember_password.toggled.connect(self.save_wifi_preferences)

        self.curve_radar_eigenvalue = []
        self.curve_radar_eigenvalue_threshold = []
        # self.graphicsView_eigenvalues.setYRange(0.95, 1.0)
        self.graphicsView_eigenvalues.addLegend()
        self.graphicsView_eigenvalues.showGrid(x=True, y=True)

        self.dateTimeEdit_statistics_time.setDateTime(g_current_time)
        self.statistic_config = pd.Series(index=['time', 'mode', 'auto_update'],
                                          data=[
            self.dateTimeEdit_statistics_time.dateTime().toPyDateTime(),
                                            self.comboBox_statistics_mode.currentData(),
            self.checkBox_statistics_auto_update.isChecked()
        ])

        for i in range(RADAR_targetS_LEN):
            curve_eigenvalue = self.graphicsView_eigenvalues.plot(
                g_radar_eigenvalue_array[:, i], name=RADAR_WAVEFORM_NAMES[i], pen=g_radar_eigenvalue_color[i])
            curve_eigenvalue_threshold = self.graphicsView_eigenvalues.plot(
                g_radar_eigenvalue_threshold_array[:, i],
                name=RADAR_WAVEFORM_NAMES[i] + '_' + RADAR_targetS_NAMES[i] + '_threshold',
                pen=g_radar_eigenvalue_threshold_color[i])
            self.curve_radar_eigenvalue.append(curve_eigenvalue)
            self.curve_radar_eigenvalue_threshold.append(
                curve_eigenvalue_threshold)

        self.model_radio_header = QStandardItemModel(
            1, len(g_radio_header_pd.columns.values))
        self.model_radio_header.setHorizontalHeaderLabels(
            [RADIO_HEADER_LABELS_ZH.get(name, name) for name in g_radio_header_pd.columns.values])
        self.tableView_radioHeader.setModel(self.model_radio_header)
        self.tableView_radioHeader.horizontalHeader(
        ).setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tableView_values = {
            'sig_mode': ['非 HT（11bg）', 'HT（11n）', 'VHT（11ac）'],
            'mcs': [f'MCS{i}' for i in range(76)],
            'cwb': ['20MHz', '40MHz'],
            'aggregation': ['MPDU', 'AMPDU'],
            'channel_secondary': ['无', '上方', '下方'],
            'stbc': ['非 STBC', 'STBC'],
            'sgi': ['长 GI', '短 GI'],
        }

        self.model_device_info = QStandardItemModel(
            len(DEVICE_INFO_COLUMNS_NAMES), 2)
        self.tableView_device_info.setModel(self.model_device_info)
        self.tableView_device_info.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        self.tableView_device_info.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        self.model_status_record = QStandardItemModel(
            1, len(g_status_record_pd.columns.values))
        self.model_status_record.setHorizontalHeaderLabels(
            ['房间状态', '人员状态', '持续时间', '开始时间', '结束时间'])
        self.tableView_status_record.setModel(self.model_status_record)
        self.tableView_status_record.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        self.tableView_status_record.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        self.model_radar_data_room = QStandardItemModel(len(
            g_radar_data_room_pd.columns.values), len(g_radar_data_room_pd.columns.values))
        self.model_radar_data_room.setHorizontalHeaderLabels(
            ['状态', '阈值', '数值', '最大值', '最小值', '平均值', '标准差'])
        self.tableView_radar_data_room.setModel(self.model_radar_data_room)
        self.tableView_radar_data_room.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        self.model_radar_data_human = QStandardItemModel(len(
            g_radar_data_human_pd.columns.values), len(g_radar_data_human_pd.columns.values))
        self.model_radar_data_human.setHorizontalHeaderLabels(
            ['状态', '阈值', '数值', '最大值', '最小值', '平均值', '标准差'])
        self.tableView_radar_data_human.setModel(self.model_radar_data_human)
        self.tableView_radar_data_human.horizontalHeader(
        ).setSectionResizeMode(QHeaderView.ResizeToContents)

        evaluate_STATISTICS_COLUMNS_NAMES = ['类型', '数量', '占比']
        self.model_evaluate_statistics = QStandardItemModel(
            len(evaluate_STATISTICS_COLUMNS_NAMES), 3)
        self.model_evaluate_statistics.setHorizontalHeaderLabels(
            evaluate_STATISTICS_COLUMNS_NAMES)
        self.model_evaluate_statistics.setItem(
            0, 0, QStandardItem('无人 / 静止'))
        self.model_evaluate_statistics.setItem(1, 0, QStandardItem('无人 / 移动'))
        self.model_evaluate_statistics.setItem(
            2, 0, QStandardItem('有人 / 静止'))
        self.model_evaluate_statistics.setItem(
            3, 0, QStandardItem('有人 / 移动'))

        self.pushButton_predict_config.released.connect(self.command_predict_config)
        self.pushButton_statistics_config.released.connect(
            self.show_statistics_status_record_move)
        self.comboBox_statistics_mode.activated.connect(
            self.show_statistics_status_record_move)
        # self.pushButton_evaluate_config.released.connect(self.command_evaluate_config)

        self.pushButton_router_connect.released.connect(
            self.command_router_connect)
        self.comboBox_send_mode.currentTextChanged.connect(self.command_send_mode)
        self.pushButton_serial_connect.released.connect(self.toggle_serial_connection)
        self.comboBox_serial_port.currentTextChanged.connect(self.save_serial_port)
        self.pushButton_serial_refresh.released.connect(self.refresh_serial_ports)
        self.doubleSpinBox_tx_rx_distance.valueChanged.connect(self.save_tx_rx_distance)
        self.pushButton_command.released.connect(self.command_custom)

        self.comboBox_command.activated.connect(self.comboBox_command_show)

        self.pushButton_collect_start.released.connect(
            self.pushButton_collect_show)
        self.pushButton_train_start.released.connect(
            self.pushButton_train_show)

        self.pushButton_collect_clean.released.connect(
            self.pushButton_collect_clean_show)

        self.checkBox_raw_data.released.connect(self.checkBox_raw_data_show)
        self.checkBox_radar_model.released.connect(self.checkBox_radar_model_show)
        self.checkBox_display_eigenvalues_table.released.connect(
            self.checkBox_display_eigenvalues_table_show)

        self.splitter_eigenvalues.setStretchFactor(0, 8)
        self.splitter_eigenvalues.setStretchFactor(1, 1)

        self.splitter_status_record.setStretchFactor(0, 10)
        self.splitter_status_record.setStretchFactor(1, 1)

        self.splitter_raw_data.setStretchFactor(0, 1)
        self.splitter_raw_data.setStretchFactor(1, 8)
        self.splitter_raw_data.setStretchFactor(2, 2)

        # Give the collection controls enough vertical space for the separate
        # participant and location metadata row at common laptop resolutions.
        self.splitter_3.setStretchFactor(0, 5)
        self.splitter_3.setStretchFactor(1, 3)
        self.splitter_3.setStretchFactor(2, 3)
        self.splitter_3.setSizes([350, 220, 230])

        self.textBrowser_log.setStyleSheet('background:black')

        self.timer_boot_command = QTimer(self)
        self.timer_boot_command.timeout.connect(self.command_boot)
        self.timer_boot_command.setInterval(3000)
        self.boot_command_attempts = 0
        # The serial worker is started by the COM-port button.  This timer is
        # started after a successful connection in toggle_serial_connection().

        self.timer_curve_subcarrier = QTimer(self)
        self.timer_curve_subcarrier.timeout.connect(self.show_curve_subcarrier)
        self.timer_curve_subcarrier.setInterval(CSI_DISPLAY_INTERVAL_MS)

        self.timer_curve_radar = QTimer(self)
        self.timer_curve_radar.timeout.connect(self.show_curve_eigenvalue)
        self.timer_curve_radar.setInterval(100)

        self.timer_eigenvalues_table = QTimer(self)
        self.timer_eigenvalues_table.timeout.connect(
            self.show_eigenvalue_table)
        self.timer_eigenvalues_table.setInterval(100)

        self.collect_saved_number = self.spinBox_collect_number.value()
        self.timer_collect_duration = QTimer(self)
        self.timer_collect_duration.setInterval(1000)
        self.timer_collect_duration.timeout.connect(self.collect_duration_tick)

        self.collect_saved_delay = self.timeEdit_collect_delay.value()
        self.timer_collect_delay = QTimer(self)
        self.timer_collect_delay.setInterval(1000)
        self.timer_collect_delay.timeout.connect(self.collect_delay_tick)
        self.collect_total_trials = 0
        self.collect_current_trial = 0
        self.collect_action_label = ''
        self.collection_action_override = None
        self.collection_role_override = None
        self.collection_label_override = None
        self.collect_delay_remaining = 0
        self.collect_duration_remaining = 0
        self._baseline_saved_duration = None
        self.active_capture_plan = None
        self.plan_item_index = -1
        self.plan_items = []
        self.plan_running = False
        self.plan_waiting_result = False
        self.plan_saved_duration = None
        self.plan_results = {}
        self.plan_start_monotonic = None
        self.capture_plan_summary = None
        self.checkBox_complex_csi.stateChanged.connect(self.update_physics_capture_config)
        self.comboBox_collect_target.currentIndexChanged.connect(self.collection_item_changed)
        self.spinBox_collect_number.setToolTip('同一动作建议至少重复 3 次，保持路线与设备位置不变。')
        self.timeEdit_collect_delay.setToolTip('每次动作前留出准备时间；改变模式后至少等待 3 秒。')
        self.pushButton_static_baseline.setToolTip('保持同一站位静止 60 秒；更换来源、模式或设备摆位后重新采集。')
        self.pushButton_empty_room.setToolTip('确保房间内无人并保持环境不变，采集 60 秒空房参考。')
        self.checkBox_wave_filtering.setToolTip('仅平滑预览；原始 I/Q 存盘不受影响。')
        self.update_physics_capture_config()

        self.train_duration = self.timeEdit_train_duration.time()
        self.timer_train_duration = QTimer(self)
        self.timer_train_duration.setInterval(1000)
        self.timer_train_duration.timeout.connect(
            self.spinBox_train_duration_show)

        self.train_delay = self.timeEdit_train_delay.time()
        self.timer_train_delay = QTimer(self)
        self.timer_train_delay.setInterval(1000)
        self.timer_train_delay.timeout.connect(self.timeEdit_train_delay_show)

        self.timer_status_record = QTimer(self)
        self.timer_status_record.timeout.connect(self.show_statistics_status_record)
        self.timer_status_record.setInterval(1000)

        self.timer_evaluate_statistics = QTimer(self)
        self.timer_evaluate_statistics.timeout.connect(self.show_evaluate_statistics)
        self.timer_evaluate_statistics.setInterval(1000)

        self.checkBox_raw_data_show()
        self.checkBox_radar_model_show()
        self.checkBox_display_eigenvalues_table_show()
        self.apply_language()

    def _setup_wifi_selector(self):
        """Add a scan-and-select control without changing the generated UI file."""
        # Move the generated Wi-Fi controls down one row so the selector is
        # visibly above the SSID/password inputs.
        for widget in (
            self.label_delay_2, self.lineEdit_router_ssid,
            self.label_duration_2, self.lineEdit_router_password,
            self.label_send_mode, self.comboBox_send_mode,
            self.checkBox_router_auto_connect, self.pushButton_router_connect,
        ):
            self.horizontalLayout_13.removeWidget(widget)
        self.horizontalLayout_13.addWidget(self.label_delay_2, 1, 0, 1, 1)
        self.horizontalLayout_13.addWidget(self.lineEdit_router_ssid, 1, 1, 1, 1)
        self.horizontalLayout_13.addWidget(self.label_duration_2, 1, 2, 1, 1)
        self.horizontalLayout_13.addWidget(self.lineEdit_router_password, 1, 3, 1, 1)
        self.horizontalLayout_13.addWidget(self.label_send_mode, 2, 0, 1, 1)
        self.horizontalLayout_13.addWidget(self.comboBox_send_mode, 2, 1, 1, 1)
        self.horizontalLayout_13.addWidget(self.checkBox_router_auto_connect, 2, 2, 1, 1)
        self.horizontalLayout_13.addWidget(self.pushButton_router_connect, 2, 3, 1, 1)

        self.comboBox_wifi_network = QComboBox(self.groupBox_11)
        self.comboBox_wifi_network.setEditable(False)
        self.comboBox_wifi_network.setMinimumWidth(180)
        self.comboBox_wifi_network.setAccessibleName('Wi-Fi network selector')
        self.comboBox_wifi_network.addItem('Scan and select Wi-Fi')
        self.pushButton_wifi_scan = QPushButton(self.groupBox_11)
        self.pushButton_wifi_scan.setObjectName('pushButton_wifi_scan')
        self.pushButton_wifi_scan.setText('扫描 Wi-Fi')
        self.label_wifi_status = QLabel(self.groupBox_11)
        self.label_wifi_status.setText('未验证')
        self.label_wifi_status.setStyleSheet('color: #666;')
        self.label_wifi_network = QLabel(self.groupBox_11)
        self.label_wifi_network.setText('Wi-Fi')
        self.horizontalLayout_13.addWidget(self.label_wifi_network, 0, 0, 1, 1)
        self.horizontalLayout_13.addWidget(self.comboBox_wifi_network, 0, 1, 1, 1)
        self.horizontalLayout_13.addWidget(self.pushButton_wifi_scan, 0, 2, 1, 1)
        self.horizontalLayout_13.addWidget(self.label_wifi_status, 0, 3, 1, 1)
        self.comboBox_wifi_network.currentIndexChanged.connect(self._select_wifi_network)
        self.pushButton_wifi_scan.released.connect(self.command_wifi_scan)
        self.checkBox_remember_password = QCheckBox(self.groupBox_11)
        self.checkBox_remember_password.setObjectName('checkBox_remember_password')
        self.checkBox_remember_password.setChecked(False)
        self.horizontalLayout_13.addWidget(self.checkBox_remember_password, 3, 1, 1, 2)

    def command_wifi_scan(self):
        if not self.serial_controller.is_connected():
            self.label_wifi_status.setText(self.tr_text('请先连接串口', 'Connect the serial port first'))
            self.label_wifi_status.setStyleSheet('color: #b00020;')
            return
        self.comboBox_wifi_network.clear()
        self.comboBox_wifi_network.addItem(self.tr_text('正在扫描…', 'Scanning…'))
        self.label_wifi_status.setText(self.tr_text('扫描中…', 'Scanning…'))
        self.label_wifi_status.setStyleSheet('color: #666;')
        self.serial_queue_write.put('wifi_scan')

    def _select_wifi_network(self, _index):
        ssid = self.comboBox_wifi_network.currentData()
        if ssid:
            self.lineEdit_router_ssid.setText(str(ssid))

    @staticmethod
    def _console_quote(value):
        """Quote one esp-console argument while preserving spaces/symbols."""
        return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'

    def tr_text(self, zh, en):
        from ui_i18n import localize_text
        return localize_text(en if self.language == 'en' else zh, self.language)

    def _arrange_collection_metadata(self):
        """Lay out identity and radio-domain fields used for grouped evaluation."""
        metadata_layout = self.horizontalLayout_collect_metadata
        self.verticalLayout_3.removeItem(metadata_layout)
        self.label_session_id = QLabel(self.groupBox_18)
        self.lineEdit_session_id = QLineEdit(self.groupBox_18)
        self.lineEdit_session_id.setMaxLength(64)
        self.label_target_mac = QLabel(self.groupBox_18)
        self.label_router_id = QLabel(self.groupBox_18)
        self.label_sender_id = QLabel(self.groupBox_18)
        self.lineEdit_target_mac = QLineEdit(self.groupBox_18)
        self.lineEdit_router_id = QLineEdit(self.groupBox_18)
        self.lineEdit_sender_id = QLineEdit(self.groupBox_18)
        self.pushButton_use_current_mac = QPushButton(self.groupBox_18)
        self.pushButton_use_current_mac.setMaximumWidth(100)
        self.pushButton_use_current_mac.clicked.connect(self.use_current_target_mac)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        fields = (
            (self.label_participant_id, self.lineEdit_participant_id),
            (self.label_room_id, self.lineEdit_room_id),
            (self.label_receiver_id, self.lineEdit_receiver_id),
            (self.label_router_id, self.lineEdit_router_id),
            (self.label_sender_id, self.lineEdit_sender_id),
            (self.label_session_id, self.lineEdit_session_id),
        )
        for index, (label, editor) in enumerate(fields):
            block_row = (index // 3) * 2
            column = index % 3
            grid.addWidget(label, block_row, column)
            grid.addWidget(editor, block_row + 1, column)
        grid.addWidget(self.label_target_mac, 4, 0, 1, 3)
        target_mac_layout = QHBoxLayout()
        target_mac_layout.addWidget(self.lineEdit_target_mac, 1)
        target_mac_layout.addWidget(self.pushButton_use_current_mac)
        grid.addLayout(target_mac_layout, 5, 0, 1, 3)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        self.verticalLayout_3.insertLayout(0, grid)
        self.collection_metadata_layout = grid

    def _arrange_display_panels(self):
        from research_ui import arrange_main_pages
        arrange_main_pages(self)

    def _detach_collection_panel(self):
        """Move Collection out of Radar so it remains visible independently."""
        radar_layout = self.layoutWidget2.layout()
        if radar_layout is not None:
            radar_layout.removeWidget(self.groupBox_18)
        self.groupBox_18.setParent(self.centralwidget)
        self.groupBox_18.setTitle('Collection')
        self.layoutWidget2.hide()
        self.splitter_3.setSizes([1, 1, 0])

    def _arrange_radar_controls(self):
        """Use two compact rows so the Raw data panel can keep most width."""
        control_widget = self.widget_31
        old_layout = control_widget.layout()
        if old_layout is None:
            return
        widgets = [old_layout.itemAt(i).widget() for i in range(old_layout.count())]
        widgets = [widget for widget in widgets if widget is not None]
        for widget in widgets:
            old_layout.removeWidget(widget)
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        pairs = [
            (self.label_number_3, self.doubleSpinBox_predict_someone_sensitivity),
            (self.label_number_5, self.doubleSpinBox_predict_move_sensitivity),
        ]
        for column, (label, editor) in enumerate(pairs):
            grid.addWidget(label, 0, column * 2)
            grid.addWidget(editor, 0, column * 2 + 1)
        grid.addWidget(self.label_duration_7, 1, 0)
        grid.addWidget(self.spinBox_predict_buffer_size, 1, 1)
        grid.addWidget(self.spinBox_predict_outliers_number, 1, 3)
        grid.addWidget(self.checkBox_display_eigenvalues_table, 2, 0, 1, 2)
        grid.addWidget(self.pushButton_predict_config, 2, 2, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(5, 1)
        old_layout.addLayout(grid)
        self.radar_controls_layout = grid

    def _arrange_collection_controls(self):
        """Wrap collection action, timing and trial controls into readable rows."""
        controls_layout = self.horizontalLayout_9
        self.verticalLayout_3.removeItem(controls_layout)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.addWidget(self.pushButton_empty_room, 0, 0, 1, 2)
        grid.addWidget(self.pushButton_static_baseline, 0, 2, 1, 2)
        grid.addWidget(self.label_target_4, 1, 0)
        grid.addWidget(self.comboBox_collect_target, 1, 1, 1, 3)
        grid.addWidget(self.label_delay, 2, 0)
        grid.addWidget(self.timeEdit_collect_delay, 2, 1)
        grid.addWidget(self.label_duration, 2, 2)
        grid.addWidget(self.spinBox_collect_duration, 2, 3)
        grid.addWidget(self.label_number, 3, 0)
        grid.addWidget(self.spinBox_collect_number, 3, 1)
        grid.addWidget(self.pushButton_collect_clean, 3, 2)
        grid.addWidget(self.pushButton_collect_start, 3, 3)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 0)
        grid.setColumnStretch(3, 1)
        self.verticalLayout_3.insertLayout(1, grid)
        self.collection_controls_layout = grid
        self.label_capture_plan = QLabel(self.groupBox_18)
        self.comboBox_plan_condition = QComboBox(self.groupBox_18)
        self.comboBox_plan_condition.addItem('A：按类别分块', 'A_block')
        self.comboBox_plan_condition.addItem('B：约束随机', 'B_random')
        self.comboBox_plan_condition.addItem('C：共同测试随机', 'C_common_test')
        self.spinBox_plan_groups = QSpinBox(self.groupBox_18)
        self.spinBox_plan_groups.setRange(1, 50)
        self.spinBox_plan_groups.setValue(1)
        self.spinBox_plan_repeats = QSpinBox(self.groupBox_18)
        self.spinBox_plan_repeats.setRange(1, 100)
        self.spinBox_plan_repeats.setValue(6)
        self.spinBox_plan_duration = QSpinBox(self.groupBox_18)
        self.spinBox_plan_duration.setRange(1, 3600)
        self.spinBox_plan_duration.setValue(10)
        self.spinBox_plan_rest = QSpinBox(self.groupBox_18)
        self.spinBox_plan_rest.setRange(0, 3600)
        self.spinBox_plan_rest.setValue(10)
        self.spinBox_plan_seed = QSpinBox(self.groupBox_18)
        self.spinBox_plan_seed.setRange(0, 2_000_000_000)
        self.spinBox_plan_seed.setValue(int(time.time_ns() % 2_000_000_000))
        self.pushButton_plan_generate = QPushButton(self.groupBox_18)
        self.pushButton_plan_start = QPushButton(self.groupBox_18)
        self.label_plan_summary = QLabel(self.groupBox_18)
        self.label_plan_summary.setWordWrap(True)
        self.pushButton_plan_generate.clicked.connect(self.generate_capture_plan)
        self.pushButton_plan_start.clicked.connect(self.start_capture_plan)
        plan_row = QGridLayout()
        plan_row.setHorizontalSpacing(6)
        plan_row.addWidget(self.label_capture_plan, 0, 0)
        plan_row.addWidget(self.comboBox_plan_condition, 0, 1, 1, 3)
        plan_row.addWidget(QLabel('组数'), 1, 0)
        plan_row.addWidget(self.spinBox_plan_groups, 1, 1)
        plan_row.addWidget(QLabel('每类次数'), 1, 2)
        plan_row.addWidget(self.spinBox_plan_repeats, 1, 3)
        plan_row.addWidget(QLabel('动作时长(s)'), 2, 0)
        plan_row.addWidget(self.spinBox_plan_duration, 2, 1)
        plan_row.addWidget(QLabel('动作间休息(s)'), 2, 2)
        plan_row.addWidget(self.spinBox_plan_rest, 2, 3)
        plan_row.addWidget(self.pushButton_plan_generate, 3, 0, 1, 2)
        plan_row.addWidget(self.pushButton_plan_start, 3, 2, 1, 2)
        plan_row.addWidget(self.label_plan_summary, 4, 0, 1, 4)
        plan_row.addWidget(QLabel('随机种子（先登记再生成）'), 5, 0, 1, 2)
        plan_row.addWidget(self.spinBox_plan_seed, 5, 2, 1, 2)
        plan_row.setColumnStretch(1, 1)
        plan_row.setColumnStretch(3, 1)
        from research_ui import install_experiment_tabs
        install_experiment_tabs(self, plan_row)
        self.capture_plan_layout = plan_row
        self.update_capture_plan_text()

    def update_capture_plan_text(self):
        if not hasattr(self, 'label_capture_plan'):
            return
        self.label_capture_plan.setText(self.tr_text('采集计划', 'Capture plan'))
        self.pushButton_plan_generate.setText(self.tr_text('生成顺序表', 'Generate plan'))
        self.pushButton_plan_start.setText(self.tr_text('停止计划采集', 'Stop plan') if getattr(self, 'plan_running', False) else self.tr_text('开始计划采集', 'Start plan'))
        summary = getattr(self, 'capture_plan_summary', None)
        if summary:
            from ui_i18n import localize_text
            current_status = self.label_plan_summary.text()
            shown = current_status if getattr(self, 'plan_running', False) and current_status else summary
            self.label_plan_summary.setText(localize_text(shown, self.language))
        else:
            self.label_plan_summary.setText(self.tr_text(
                '先生成顺序表；采集中不要退出程序或拔出串口。',
                'Generate a plan first; do not exit or unplug the serial device during capture.'))

    def _plan_actions(self):
        """Return the fixed pilot action set, independent of the current single-action combobox."""
        actions = list((self.experiment_config or {}).get('plan_actions', ['static', 'sit down', 'stand up']))
        if len(actions) != 3 or set(actions) != {'static', 'sit down', 'stand up'}:
            raise ValueError('plan_actions 必须恰好包含 static、sit down、stand up，可改变排列顺序。')
        return actions

    def generate_capture_plan(self):
        if self.plan_running or self.timer_collect_duration.isActive() or self.timer_collect_delay.isActive():
            return
        try:
            condition = self.comboBox_plan_condition.currentData()
            plan = build_plan(
                order_condition=condition,
                actions=self._plan_actions(),
                groups=self.spinBox_plan_groups.value(),
                repeats_per_action=self.spinBox_plan_repeats.value(),
                duration_s=self.spinBox_plan_duration.value(),
                rest_s=self.spinBox_plan_rest.value(),
                seed=self.spinBox_plan_seed.value(),
            )
            plan_path = Path(self.data_root) / 'plans' / f'{plan.protocol_id}_{condition}_{datetime.now():%Y%m%d_%H%M%S_%f}.json'
            save_plan(plan, plan_path)
            self.active_capture_plan = plan
            self.active_plan_path = plan_path.resolve()
            self.active_plan_sha256 = sha256_file(plan_path)
            self.plan_items = list(plan.items)
            self.plan_item_index = -1
            self.capture_plan_summary = self.tr_text(
                f'已生成 {condition}：{plan.groups} 组，{plan.trial_count} 个动作，种子 {plan.seed}；动作与休息共 {plan.estimated_seconds // 60} 分 {plan.estimated_seconds % 60} 秒（另加首段准备与保存确认）；顺序表：{plan_path}。请勿中途退出。',
                f'Generated {condition}: {plan.groups} group(s), {plan.trial_count} trials, seed {plan.seed}; actions and rest {plan.estimated_seconds // 60}m {plan.estimated_seconds % 60}s (plus initial preparation and save confirmation); plan: {plan_path}. Do not exit during capture.')
            self.update_capture_plan_text()
            self.show_textBrowser_log(self.capture_plan_summary)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, self.tr_text('采集计划错误', 'Capture plan error'), str(exc))

    def _apply_plan_item(self, item: PlanItem):
        self.collection_action_override = item.label
        self.collection_label_override = item.label
        self.collect_current_trial = item.trial_index
        self.collect_action_label = item.label
        self.spinBox_collect_duration.setValue(self.active_capture_plan.duration_s)
        self.serial_queue_write.put({'type': 'capture_context', 'context': {
            'protocol_id': self.active_capture_plan.protocol_id,
            'paper_id': getattr(self, 'active_paper_id', ''),
            'paper_protocol': getattr(self, 'active_paper_protocol', ''),
            'order_condition': item.order_condition,
            'random_seed': item.seed,
            'planned_label': item.label,
            'planned_trial_index': item.trial_index,
            'plan_path': str(self.active_plan_path),
            'plan_sha256': self.active_plan_sha256,
            'operator_pause': False,
            'deviation_reason': '',
        }})

    def start_capture_plan(self):
        if self.plan_running:
            self.finish_collection(send_stop=True)
            self.pushButton_plan_start.setText(self.tr_text('开始计划采集', 'Start plan'))
            return
        if hasattr(self, 'gain_panel') and (self.gain_panel.active or not self.gain_auto_confirmed()):
            return
        if self.timer_collect_duration.isActive() or self.timer_collect_delay.isActive():
            return
        # Generate from the displayed controls, including seed, immediately
        # before locking them. Never execute a stale cached plan.
        self.active_capture_plan = None
        if self.active_capture_plan is None:
            self.generate_capture_plan()
        if not self.active_capture_plan or not self.plan_items:
            return
        if self.experiment_config is None:
            QMessageBox.warning(self, self.tr_text('需要实验 session', 'Experiment session required'),
                                self.tr_text('请先建立实验 session。', 'Create an experiment session first.'))
            return
        if self.comboBox_send_mode.currentText() != 'router_ping':
            QMessageBox.warning(self, self.tr_text('链路模式不匹配', 'Link mode mismatch'),
                                self.tr_text('顺序计划主实验要求 router_ping。', 'The order plan requires router_ping.'))
            return
        capture_config = acquisition_defaults(dict(self.experiment_config or {}))
        capture_config.update(target_mac=self.lineEdit_target_mac.text().strip().lower(),
                              send_mode=self.comboBox_send_mode.currentText())
        current_link = dict(self.link_state)
        current_link['telemetry_age_s'] = current_link.get('telemetry_age_s', 99) + time.monotonic() - self.link_received_at
        error = preflight_error(capture_config, current_link)
        if error:
            QMessageBox.warning(self, self.tr_text('采集条件未满足', 'Capture preflight failed'), error)
            return
        self.experiment_config.update(capture_config)
        self.collection_role_override = 'activity'
        if not self.apply_collection_metadata():
            self.collection_role_override = None
            return
        if bool(self.experiment_config.get('require_static_baseline', True)):
            baseline = session_baseline_status(self._session_collection_root(), self.experiment_config)
            if not baseline['ready']:
                QMessageBox.warning(self, self.tr_text('静态基线未完成', 'Static baseline missing'), baseline['reason'])
                self.collection_role_override = None
                return
        self.plan_running = True
        self.plan_waiting_result = False
        self.plan_results = {}
        self.plan_saved_duration = self.spinBox_collect_duration.value()
        self.update_physics_capture_config()
        self.plan_start_monotonic = time.monotonic()
        self.plan_item_index = 0
        self.collect_saved_delay = self.timeEdit_collect_delay.value()
        self.collect_saved_number = self.spinBox_collect_number.value()
        self.collect_total_trials = len(self.plan_items)
        self.set_collect_inputs_enabled(False)
        self.pushButton_plan_start.setEnabled(True)
        self.pushButton_collect_start.setEnabled(False)
        self.pushButton_collect_start.setText(self.tr_text('停止', 'Stop'))
        self._apply_plan_item(self.plan_items[0])
        self.pushButton_plan_start.setText(self.tr_text('停止计划采集', 'Stop plan'))
        self.start_collection_wait()

    def gain_auto_confirmed(self):
        panel = getattr(self, 'gain_panel', None)
        if panel is None:
            return True
        status = panel.status
        age = time.monotonic() - panel.received
        if automatic_gain_ready(status, age):
            return True

        tr = self.tr_text
        rate = self.link_state.get('target_rate_hz')
        if not self.serial_controller.is_connected():
            message = tr('请先连接接收板串口。', 'Connect the receiver serial port first.')
        elif status.get('protocol') == 1 and (status.get('forced') or status.get('driver_status') == 2):
            self.serial_queue_write.put('gain auto')
            message = tr('已请求恢复自动增益。等增益状态显示“自动”且目标 CSI 恢复后，再开始采集。',
                         'Automatic gain requested. Wait for automatic mode and target CSI before starting.')
        else:
            self.serial_queue_write.put('gain status')
            if rate is not None and rate <= 0:
                message = tr('当前目标 CSI 为 0.0 Hz。确认发射板已供电，接收板已连到目标热点。等有效帧恢复后再开始采集。',
                             'Target CSI is at 0.0 Hz. Check transmitter power and the receiver connection to the target access point. Start after valid frames resume.')
            elif status.get('protocol') != 1 or age > 3:
                message = tr('尚未收到最新的增益状态，已重新查询。待读取到接收板状态后再试。',
                             'No recent gain report. A new status query was sent. Wait for a receiver report and try again.')
            elif status.get('api_result') != 0:
                message = tr('接收板报告增益操作失败。请点击“恢复自动增益”，待读回状态后再试。',
                             'The receiver reported a gain error. Select Restore automatic gain and wait for a fresh report.')
            else:
                message = tr('自动增益需要至少 10 个接收包，且最近收到的包需在 1.5 秒内。等接收稳定后再开始采集。',
                             'Automatic gain requires at least 10 received packets and a packet within the last 1.5 seconds. Wait for reception to stabilize.')
        QMessageBox.warning(self, tr('自动增益核验', 'Automatic gain check'), message)
        return False

    def _arrange_experiment_controls(self):
        """Add the operator-facing session/config and output controls."""
        layout = QGridLayout()
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(4)
        self.label_session_controls = QLabel(self.groupBox_18)
        self.label_data_root = QLabel(self.groupBox_18)
        layout.addWidget(self.label_session_controls, 0, 0)
        layout.addWidget(self.pushButton_new_experiment, 0, 1)
        layout.addWidget(self.pushButton_load_experiment, 0, 2)
        layout.addWidget(self.pushButton_save_experiment, 0, 3)
        layout.addWidget(self.label_data_root, 1, 0)
        layout.addWidget(self.lineEdit_data_root, 1, 1, 1, 2)
        layout.addWidget(self.pushButton_choose_data_root, 1, 3)
        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(2, 1)
        self.verticalLayout_3.insertLayout(1, layout)
        self.experiment_controls_layout = layout

    def _apply_default_display_sizes(self):
        total_width = max(self.splitter_display.width(), 900)
        self.splitter_display.setSizes([
            total_width // 2,
            total_width - (total_width // 2),
        ])

    def _configure_connection_inputs(self):
        """Reserve enough width for long SSIDs, passwords and port names."""
        for widget in (self.lineEdit_router_ssid, self.lineEdit_router_password):
            widget.setMinimumWidth(220)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            widget.setClearButtonEnabled(True)
        self.horizontalLayout_13.setColumnStretch(0, 0)
        self.horizontalLayout_13.setColumnStretch(1, 1)
        self.horizontalLayout_13.setColumnStretch(2, 0)
        self.horizontalLayout_13.setColumnStretch(3, 1)
        self.comboBox_serial_port.setMinimumWidth(180)

    def refresh_serial_ports(self):
        """Refresh detected ports while preserving a saved or typed port."""
        saved_port = str(
            self.serial_controller.port or self.selected_serial_port()
            or self._initial_serial_port or self.gui_config.get('serial_port', '')
        ).strip()
        detected = []
        try:
            detected = sorted(list_ports.comports(), key=lambda item: item.device)
        except Exception as exc:
            self.show_textBrowser_log(f'<font color="yellow">无法枚举串口：{exc}</font>')

        self.comboBox_serial_port.blockSignals(True)
        self.comboBox_serial_port.clear()
        for port_info in detected:
            label = port_info.device
            description = str(port_info.description or '').strip()
            if description and description.lower() != 'n/a':
                label = f'{port_info.device} - {description}'
            self.comboBox_serial_port.addItem(label, port_info.device)
        self.comboBox_serial_port.blockSignals(False)

        if saved_port:
            index = self.comboBox_serial_port.findData(saved_port)
            if index >= 0:
                self.comboBox_serial_port.setCurrentIndex(index)
            else:
                self.comboBox_serial_port.setEditText(saved_port)
        elif not detected:
            self.comboBox_serial_port.setEditText('')

    def selected_serial_port(self):
        port = self.comboBox_serial_port.currentData()
        if not port:
            port = self.comboBox_serial_port.currentText()
        return str(port or '').strip().split(' - ', 1)[0]

    def save_serial_port(self, _text=None):
        port = self.selected_serial_port()
        if port:
            self.save_gui_config(serial_port=port)

    def save_tx_rx_distance(self, value):
        self.save_gui_config(distance_m=round(float(value), 2))

    def _session_collection_root(self):
        config = self.experiment_config or {}
        room_id = self.lineEdit_room_id.text().strip() or str(config.get('room_id', 'ROOM'))
        date_text = str(config.get('date') or datetime.now().strftime('%Y-%m-%d'))
        return Path(self.data_root) / room_id / date_text

    def refresh_baseline_status(self):
        if not hasattr(self, 'label_baseline_status') or not hasattr(self, 'label_empty_room_status'):
            return
        if not self.experiment_config:
            self.label_baseline_status.setText(self.tr_text(
                '尚未建立实验 session：请点击“新建实验”或“加载配置”。',
                'No experiment session is active: select New session or Load.'))
            self.label_baseline_status.setStyleSheet('color: #996515;')
            self.label_empty_room_status.setText(self.tr_text(
                '空房参考：未采集（请先建立实验 session）',
                'Empty-room reference: not recorded (create a session first).'))
            self.label_empty_room_status.setStyleSheet('color: #996515;')
            return
        status = session_baseline_status(self._session_collection_root(), self.experiment_config)
        if status['ready']:
            self.label_baseline_status.setText(self.tr_text(
                f"人员站立静止基线通过：{status['recording_id']}",
                f"Standing-person baseline ready: {status['recording_id']}"))
            self.label_baseline_status.setStyleSheet('color: green; font-weight: 600;')
        else:
            self.label_baseline_status.setText(self.tr_text(
                f"正式动作前需完成人员站立静止基线 {status['minimum_s']:.0f} 秒（{status['reason']}）",
                f"A {status['minimum_s']:.0f} s standing-person baseline is required before activities ({status['reason']})."))
            self.label_baseline_status.setStyleSheet('color: #b00020; font-weight: 600;')
        empty_status = session_reference_status(
            self._session_collection_root(), self.experiment_config, 'empty_room_reference',
            float(self.experiment_config.get('empty_room_min_duration_s', 60) or 60))
        if empty_status['ready']:
            self.label_empty_room_status.setText(self.tr_text(
                f"空房参考通过：{empty_status['recording_id']}",
                f"Empty-room reference ready: {empty_status['recording_id']}"))
            self.label_empty_room_status.setStyleSheet('color: green; font-weight: 600;')
        else:
            self.label_empty_room_status.setText(self.tr_text(
                f"空房参考：未通过（{empty_status['reason']}）",
                f"Empty-room reference: not ready ({empty_status['reason']})"))
            self.label_empty_room_status.setStyleSheet('color: #b00020; font-weight: 600;')

    def use_current_target_mac(self):
        value = self.link_state.get('bssid', '') if self.link_state.get('connected') else ''
        try:
            value = normalize_mac(value)
        except ValueError:
            value = ''
        if time.monotonic() - self.link_received_at > 3:
            value = ''
        if not value:
            QMessageBox.warning(
                self, self.tr_text('没有可用 MAC', 'No MAC available'),
                self.tr_text('尚未核验已连接 AP，请先连接 Wi-Fi。',
                             'Connect Wi-Fi to verify the associated AP first.'))
            return
        self.lineEdit_target_mac.setText(value)
        self.show_textBrowser_log(self.tr_text(
            f'目标 MAC 已设为已连接 AP：{value}',
            f'Target MAC set to associated AP: {value}'))

    def start_static_baseline(self):
        if self.pushButton_collect_start.text() not in {'开始', 'Start'}:
            return
        if not self.experiment_config:
            QMessageBox.warning(
                self, self.tr_text('实验 session 未建立', 'No experiment session'),
            self.tr_text('请先点击“新建实验”或“加载配置”，再采集人员站立静止基线。',
                         'Select New session or Load before recording the standing-person baseline.'))
            return
        self.collection_action_override = 'static'
        self.collection_role_override = 'static_reference'
        self.collection_label_override = self.tr_text(
            '60 秒静态人员基线', '60 s static-person baseline')
        minimum_s = int(float(self.experiment_config.get('baseline_min_duration_s', 60) or 60))
        self._baseline_saved_duration = self.spinBox_collect_duration.value()
        self.spinBox_collect_duration.setValue(max(60, minimum_s))
        self.spinBox_collect_number.setValue(1)
        self.update_physics_capture_config()
        self.pushButton_collect_show()
        self._restore_reference_duration_if_not_started()

    def start_empty_room_reference(self):
        if self.pushButton_collect_start.text() not in {'开始', 'Start'}:
            return
        if not self.experiment_config:
            QMessageBox.warning(
                self, self.tr_text('实验 session 未建立', 'No experiment session'),
                self.tr_text('请先点击“新建实验”或“加载配置”，再采集空房参考。',
                             'Select New session or Load before recording the empty-room reference.'))
            return
        self.collection_action_override = 'none'
        self.collection_role_override = 'empty_room_reference'
        self.collection_label_override = self.tr_text('60 秒空房参考（无人环境）', '60 s empty-room reference')
        self._baseline_saved_duration = self.spinBox_collect_duration.value()
        self.timeEdit_collect_delay.setValue(15)
        self.spinBox_collect_duration.setValue(60)
        self.spinBox_collect_number.setValue(1)
        self.update_physics_capture_config()
        self.pushButton_collect_show()
        self._restore_reference_duration_if_not_started()

    def _restore_reference_duration_if_not_started(self):
        if self.pushButton_collect_start.text() not in {'开始', 'Start'}:
            return
        if self._baseline_saved_duration is None:
            return
        if self.collection_role_override == 'empty_room_reference':
            self.timeEdit_collect_delay.setValue(3)
            self.spinBox_collect_duration.setValue(3)
        else:
            self.spinBox_collect_duration.setValue(self._baseline_saved_duration)
        self._baseline_saved_duration = None
        self.collection_action_override = None
        self.collection_role_override = None
        self.collection_label_override = None
        self.update_physics_capture_config()

    def update_serial_connection_ui(self, status=None):
        connected = self.serial_controller.is_connected()
        port = self.serial_controller.port or self.selected_serial_port()
        if connected:
            self.label_serial_status.setText(
                self.tr_text(f'已连接：{port}', f'Connected: {port}'))
            self.label_serial_status.setStyleSheet('color: green; font-weight: 600;')
            self.pushButton_serial_connect.setText(self.tr_text('断开', 'Disconnect'))
            self.pushButton_serial_connect.setStyleSheet('color: red;')
            self.comboBox_serial_port.setEnabled(False)
        else:
            self.label_serial_status.setText(
                status or self.tr_text('未连接', 'Disconnected'))
            self.label_serial_status.setStyleSheet('color: #666;')
            self.pushButton_serial_connect.setText(self.tr_text('连接', 'Connect'))
            self.pushButton_serial_connect.setStyleSheet('color: black;')
            self.comboBox_serial_port.setEnabled(True)

    def toggle_serial_connection(self):
        if self.serial_controller.is_connected():
            self.finish_collection(send_stop=True)
            self.timer_boot_command.stop()
            self.serial_controller.stop()
            self.set_wifi_state('disconnected')
            self.update_serial_connection_ui()
            return

        port = self.selected_serial_port()
        if not port:
            QMessageBox.warning(self, self.tr_text('串口缺失', 'Serial port missing'),
                                 self.tr_text('请选择或输入 ESP32 的 COM 端口。',
                                              'Select or enter the ESP32 COM port.'))
            return
        self.save_serial_port(port)
        if not self.serial_controller.start(port):
            self.update_serial_connection_ui(self.tr_text('连接失败', 'Connection failed'))
            return
        self.update_serial_connection_ui()
        self.boot_command_attempts = 0
        self.command_boot()
        self.timer_boot_command.start()


    def save_gui_config(self, **updates):
        self.gui_config.update(updates)
        try:
            self.gui_config_path.write_text(
                json.dumps(self.gui_config, ensure_ascii=False, indent=2), encoding='utf-8'
            )
        except Exception as e:
            print(f'Failed to save GUI config: {e}')

    def _data_root_config_value(self):
        """Keep the built-in output location portable across computers."""
        root = Path(self.data_root)
        working_root = Path.cwd().resolve()
        try:
            relative_root = root.resolve().relative_to(working_root)
            return str(relative_root) if str(relative_root) else '.'
        except (OSError, ValueError):
            return str(root)

    def _experiment_template(self):
        template_path = Path(__file__).resolve().parent / 'config' / 'experiment_config.example.json'
        try:
            return json.loads(template_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return {
                'schema_version': 'csi-experiment-manifest/1.1',
                'collector_version': 'console-csi-v7-research',
                'complex_csi_enabled': True,
                'csi_component_order': 'imag_real_interleaved',
                'channel_filter_enabled': False,
                'csi_scale_shift': 0,
                'calibration_role': 'activity',
                'require_static_baseline': True,
                'baseline_min_duration_s': 60,
                'minimum_target_mac_fraction': 0.95,
                'minimum_dominant_phy_fraction': 0.95,
                'minimum_telemetry_samples': 1,
            }

    def _config_from_ui(self):
        session_id = self.lineEdit_session_id.text().strip()
        if not session_id:
            raise ValueError('请填写 session_id，或点击“新建实验”。')
        config = dict(self.experiment_config or self._experiment_template())
        receiver_id = self.lineEdit_receiver_id.text().strip()
        router_id = self.lineEdit_router_id.text().strip()
        sender_id = self.lineEdit_sender_id.text().strip()
        config.update({
            'participant_id': self.lineEdit_participant_id.text().strip(),
            'paper_id': getattr(self, 'active_paper_id', ''),
            'paper_protocol': getattr(self, 'active_paper_protocol', ''),
            'session_id': session_id,
            'room_id': self.lineEdit_room_id.text().strip(),
            'site_id': self.lineEdit_room_id.text().strip(),
            'receiver_id': receiver_id,
            'router_id': router_id,
            'sender_id': sender_id,
            'target_mac': self.lineEdit_target_mac.text().strip(),
            'distance_m': round(float(self.doubleSpinBox_tx_rx_distance.value()), 2),
            'csi_output_type': self.csi_output_type,
            'calibration_role': self.current_calibration_role(),
            'data_root': self._data_root_config_value(),
            'send_mode': self.comboBox_send_mode.currentText(),
            'complex_csi_enabled': self.checkBox_complex_csi.isChecked(),
            'date': datetime.now().strftime('%Y-%m-%d'),
        })
        config.update(session_identity_metadata(
            session_id, receiver_id, router_id, sender_id))
        config.update(collector_identity_metadata())
        return acquisition_defaults(config)

    def _apply_experiment_config(self, config, path=None):
        if self.pushButton_collect_start.text() not in {'开始', 'Start'}:
            QMessageBox.warning(self, self.tr_text('采集进行中', 'Capture in progress'),
                                 self.tr_text('请先停止当前 trial，再切换实验配置。',
                                              'Stop the current trial before changing the experiment config.'))
            return False
        self.experiment_config = dict(config)
        self.experiment_config.setdefault('empty_room_min_duration_s', 60)
        self.experiment_config_path = Path(path).resolve() if path else None
        self.data_root = resolve_data_root(config.get('data_root', self.data_root))
        self.experiment_config['data_root'] = self._data_root_config_value()
        self.lineEdit_data_root.setText(self.data_root)
        self.lineEdit_session_id.setText(str(config.get('session_id', '')))
        self.lineEdit_participant_id.setText(str(config.get('participant_id', '')))
        self.lineEdit_room_id.setText(str(config.get('room_id', '')))
        self.lineEdit_receiver_id.setText(str(config.get('receiver_id', '')))
        self.lineEdit_router_id.setText(str(config.get('router_id', '')))
        self.lineEdit_sender_id.setText(str(config.get('sender_id', '')))
        self.lineEdit_target_mac.setText(str(config.get('target_mac', '')))
        try:
            self.doubleSpinBox_tx_rx_distance.setValue(float(config.get('distance_m', 0) or 0))
        except (TypeError, ValueError):
            self.doubleSpinBox_tx_rx_distance.setValue(0.0)
        send_mode = str(config.get('send_mode', 'router_ping'))
        mode_index = self.comboBox_send_mode.findText(send_mode)
        if mode_index >= 0:
            self.comboBox_send_mode.setCurrentIndex(mode_index)
        self.csi_output_type = str(config.get('csi_output_type', self.csi_output_type))
        self.serial_controller.set_experiment_context(self.experiment_config, self.data_root)
        self.pushButton_collect_clean.setEnabled(False)
        self.setWindowTitle(
            f"ESP CSI 研究采集 - {self.experiment_config.get('session_id', '')} - "
            f"{self.experiment_config.get('participant_id', '')} - "
            f"{self.experiment_config.get('room_id', '')} - "
            f"{self.experiment_config.get('receiver_id', '')}"
        )
        self.save_gui_config(data_root=self._data_root_config_value())
        self.refresh_baseline_status()
        return True

    def new_experiment_config(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(self.tr_text('新建实验 session', 'New experiment session'))
        form = QFormLayout(dialog)
        fields = {}
        defaults = {
            'session_id': self.lineEdit_session_id.text().strip(),
            'participant_id': self.lineEdit_participant_id.text().strip(),
            'room_id': self.lineEdit_room_id.text().strip(),
            'receiver_id': self.lineEdit_receiver_id.text().strip(),
            'router_id': self.lineEdit_router_id.text().strip(),
            'sender_id': self.lineEdit_sender_id.text().strip(),
            'target_mac': self.lineEdit_target_mac.text().strip(),
        }
        labels = {
            'session_id': 'session_id', 'participant_id': 'participant_id',
            'room_id': 'room_id', 'receiver_id': 'receiver_id',
            'router_id': 'router_id', 'sender_id': self.tr_text('sender_id（可选）', 'sender_id (optional)'),
            'target_mac': self.tr_text('目标发送 MAC', 'Target source MAC'),
        }
        for key in ('session_id', 'participant_id', 'room_id', 'receiver_id',
                    'router_id', 'sender_id', 'target_mac'):
            editor = QLineEdit(dialog)
            editor.setText(defaults[key])
            fields[key] = editor
            form.addRow(labels[key], editor)
        distance = QDoubleSpinBox(dialog)
        distance.setRange(0.01, 1000.0)
        distance.setDecimals(2)
        distance.setValue(max(0.01, self.doubleSpinBox_tx_rx_distance.value()))
        form.addRow(self.tr_text('收发距离（米）', 'Tx/Rx distance (m)'), distance)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=dialog)
        buttons.button(QDialogButtonBox.Ok).setText(self.tr_text('确定', 'OK'))
        buttons.button(QDialogButtonBox.Cancel).setText(self.tr_text('取消', 'Cancel'))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        required = ('session_id', 'participant_id', 'room_id', 'receiver_id', 'router_id', 'target_mac')
        missing = [key for key in required if not fields[key].text().strip()]
        if missing:
            QMessageBox.warning(
                self, self.tr_text('配置不完整', 'Incomplete config'),
                self.tr_text(f"以下字段不能为空：{', '.join(missing)}",
                             f"Required fields are empty: {', '.join(missing)}"))
            return
        self.lineEdit_session_id.setText(fields['session_id'].text().strip())
        self.lineEdit_participant_id.setText(fields['participant_id'].text().strip())
        self.lineEdit_room_id.setText(fields['room_id'].text().strip())
        self.lineEdit_receiver_id.setText(fields['receiver_id'].text().strip())
        self.lineEdit_router_id.setText(fields['router_id'].text().strip())
        self.lineEdit_sender_id.setText(fields['sender_id'].text().strip())
        self.lineEdit_target_mac.setText(fields['target_mac'].text().strip())
        self.doubleSpinBox_tx_rx_distance.setValue(distance.value())
        try:
            config = self._config_from_ui()
            default_path = (Path(__file__).resolve().parent / 'config' / 'sessions'
                            / f"{config['session_id']}.json")
            default_path.parent.mkdir(parents=True, exist_ok=True)
            default_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
            config = load_experiment_config(default_path)
            config['data_root'] = self.data_root
            self._apply_experiment_config(config, default_path)
            self.show_textBrowser_log(self.tr_text(
                f'新 session 已创建：{config["session_id"]}；配置：{default_path}',
                f'New session created: {config["session_id"]}; config: {default_path}'))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, self.tr_text('配置错误', 'Config error'), str(exc))

    def load_experiment_config_dialog(self):
        default_dir = Path(__file__).resolve().parent / 'config' / 'sessions'
        default_dir.mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getOpenFileName(
            self, self.tr_text('加载实验配置', 'Load experiment config'),
            str(default_dir), 'JSON (*.json)')
        if not path:
            return
        try:
            config = load_experiment_config(path)
            if 'data_root' not in config:
                config['data_root'] = self.data_root
            self._apply_experiment_config(config, path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            QMessageBox.critical(self, self.tr_text('配置加载失败', 'Config load failed'), str(exc))

    def save_experiment_config_dialog(self):
        try:
            config = self._config_from_ui()
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, self.tr_text('配置错误', 'Config error'), str(exc))
            return
        default_dir = Path(__file__).resolve().parent / 'config' / 'sessions'
        default_dir.mkdir(parents=True, exist_ok=True)
        default_path = self.experiment_config_path or (default_dir / f"{config['session_id']}.json")
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr_text('保存实验配置', 'Save experiment config'),
            str(default_path), 'JSON (*.json)')
        if not path:
            return
        path = Path(path)
        if path.suffix.lower() != '.json':
            path = path.with_suffix('.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
        config = load_experiment_config(path)
        config['data_root'] = self.data_root
        self.experiment_config_path = path.resolve()
        self._apply_experiment_config(config, path)
        self.show_textBrowser_log(self.tr_text(
            f'实验配置已保存：{path}', f'Experiment config saved: {path}'))

    def choose_data_root(self):
        if self.pushButton_collect_start.text() not in {'开始', 'Start'}:
            QMessageBox.warning(self, self.tr_text('采集进行中', 'Capture in progress'),
                                 self.tr_text('请先停止当前 trial，再切换输出目录。',
                                              'Stop the current trial before changing the output root.'))
            return
        path = QFileDialog.getExistingDirectory(
            self, self.tr_text('选择输出根目录', 'Choose data root'),
            str(Path(self.data_root).resolve()))
        if path:
            self.data_root = str(Path(path).resolve())
            self.lineEdit_data_root.setText(self.data_root)
            self.save_gui_config(data_root=self._data_root_config_value())
            if self.experiment_config is not None:
                self.experiment_config['data_root'] = self.data_root
                self.serial_controller.set_experiment_context(self.experiment_config, self.data_root)

    def save_wifi_preferences(self, _checked=None):
        updates = {
            'router_ssid': self.lineEdit_router_ssid.text(),
            'remember_password': self.checkBox_remember_password.isChecked(),
        }
        if self.checkBox_remember_password.isChecked():
            updates['router_password'] = self.lineEdit_router_password.text()
        else:
            self.gui_config.pop('router_password', None)
        self.save_gui_config(**updates)

    def change_language(self, index):
        self.language = 'en' if index == 1 else 'zh'
        self.save_gui_config(language=self.language)
        self.apply_language()

    def apply_language(self):
        en = self.language == 'en'
        self.label_language.setText('Language' if en else '界面语言')
        self.label_2.setText('Display:' if en else '显示内容：')
        self.checkBox_raw_data.setText('Raw data' if en else '原始数据')
        self.checkBox_radar_model.setText('Radar model' if en else '雷达模型')
        self.groupBox_16.setTitle('Device commands' if en else '设备命令')
        self.groupBox_11.setTitle('Wi-Fi access point (router / ESP32 SoftAP)' if en else 'Wi-Fi 接入点（路由器 / ESP32 SoftAP）')
        self.label_duration_2.setText('Password' if en else '密码')
        self.pushButton_wifi_scan.setText('Scan Wi-Fi' if en else '扫描 Wi-Fi')
        self.label_wifi_network.setText('Wi-Fi' if en else 'Wi-Fi')
        if self.comboBox_wifi_network.count() == 1:
            self.comboBox_wifi_network.setItemText(
                0, 'Scan and select Wi-Fi' if en else '扫描后选择 Wi-Fi')
        if self.label_wifi_status.text() in {'未验证', 'Not verified'}:
            self.label_wifi_status.setText('Not verified' if en else '未验证')
        self.label_send_mode.setText('Trigger' if en else '触发方式')
        self.checkBox_router_auto_connect.setText('Auto connect' if en else '自动连接')
        self.checkBox_remember_password.setText('Remember password' if en else '记住密码')
        self.label.setText('Custom command' if en else '自定义命令')
        self.groupBox_13.setTitle('Runtime log' if en else '运行日志')
        self.groupBox_radioHeader.setTitle('Receiver information' if en else '接收信息')
        self.groupBox_radar_model.setTitle('Radar model' if en else '雷达模型')
        self.groupBox_15.setTitle('Environment calibration' if en else '环境校准')
        self.label_delay_5.setText('Delay' if en else '延迟')
        self.label_delay_6.setText('Duration' if en else '持续时间')
        self.checkBox_train_add.setText('Append calibration' if en else '追加校准')
        self.groupBox_14.setTitle('Status prediction' if en else '状态预测')
        self.label_number_3.setText('Occupancy sensitivity' if en else '有人灵敏度')
        self.label_number_5.setText('Movement sensitivity' if en else '移动灵敏度')
        self.label_duration_7.setText('Outlier count' if en else '异常值数量')
        self.checkBox_display_eigenvalues_table.setText('Show data table' if en else '显示数据表')
        self.pushButton_predict_config.setText('Apply' if en else '应用配置')
        self.groupBox_19.setTitle('Statistics' if en else '统计信息')
        self.label_target_5.setText('Granularity' if en else '统计粒度')
        self.label_delay_9.setText('Time' if en else '时间')
        self.checkBox_statistics_auto_update.setText('Auto update' if en else '自动更新')
        self.pushButton_statistics_config.setText('Update' if en else '更新')
        self.groupBox_18.setTitle('Collection' if en else '采集')
        self.label_participant_id.setText('Participant label (participant_id)' if en else '人员标签（participant_id）')
        self.label_session_id.setText('Session ID' if en else '会话编号（session_id）')
        self.label_room_id.setText('Location label (room_id)' if en else '地点标签（room_id）')
        self.label_receiver_id.setText('Device label (receiver_id)' if en else '设备标签（receiver_id）')
        self.label_router_id.setText('Router label (router_id)' if en else '路由器标签（router_id）')
        self.label_sender_id.setText('Sender label (sender_id)' if en else '发送端标签（sender_id）')
        self.label_target_mac.setText('Target source MAC' if en else '目标发送 MAC')
        empty_room_index = self.comboBox_collect_target.findData('empty_room_reference')
        if empty_room_index >= 0:
            self.comboBox_collect_target.setItemText(
                empty_room_index, self.tr_text('空房参考（无人环境）', 'Empty-room reference (no person)'))
        self.pushButton_use_current_mac.setText('Connected AP' if en else '已连接 AP')
        self.label_session_controls.setText('Experiment' if en else '实验配置')
        self.pushButton_new_experiment.setText('New session' if en else '新建实验')
        self.pushButton_load_experiment.setText('Load' if en else '加载配置')
        self.pushButton_save_experiment.setText('Save' if en else '保存配置')
        self.label_data_root.setText('CSI data output root' if en else 'CSI数据输出根目录')
        self.pushButton_choose_data_root.setText('Choose folder' if en else '选择目录')
        self.pushButton_static_baseline.setText(
            'Record 60 s standing-person baseline' if en else '采集 60 秒人员站立静止基线')
        self.pushButton_empty_room.setText('Record 60 s empty room' if en else '采集 60 秒空房参考')
        self.label_tx_rx_distance.setText('Tx_Rx_Dis (m)' if en else 'Tx_Rx_Dis（米）')
        self.label_complex_csi.setText('Physics CSI' if en else '物理 CSI')
        self.checkBox_complex_csi.setText('Save complex I/Q' if en else '保存复数 I/Q')
        self.label_target_4.setText('Collection item' if en else '采集项目')
        self.label_delay.setText('Wait before each trial' if en else '每次等待')
        self.label_duration.setText('Collection duration' if en else '采集时长')
        self.label_number.setText('Number of trials' if en else '采集次数')
        self.timeEdit_collect_delay.setSuffix(' s')
        self.spinBox_collect_duration.setSuffix(' s')
        current_item = self.comboBox_collect_target.currentData()
        for index, item in enumerate(COLLECTION_ITEMS):
            label = self.tr_text('空房参考（无人环境）', 'Empty-room reference (no person)') \
                if item[0] == 'empty_room_reference' else (item[4] if en else item[3])
            self.comboBox_collect_target.setItemText(index, label)
        item_index = self.comboBox_collect_target.findData(current_item)
        if item_index >= 0:
            self.comboBox_collect_target.setCurrentIndex(item_index)
        command_labels = COMMAND_LABELS_EN if en else [item[1] for item in COMMAND_OPTIONS]
        for index, label in enumerate(command_labels):
            self.comboBox_command.setItemText(index, label)
        modes = ['Minute', 'Hour', 'Day'] if en else ['分钟', '小时', '天']
        for index, label in enumerate(modes):
            self.comboBox_statistics_mode.setItemText(index, label)
        self.lineEdit_participant_id.setPlaceholderText('e.g. P001' if en else '例如 P001')
        self.lineEdit_session_id.setPlaceholderText('e.g. P001-R01-D01-S01' if en else '例如 P001-R01-D01-S01')
        self.lineEdit_room_id.setPlaceholderText('e.g. R01 / LAB-A' if en else '例如 R01 / LAB-A')
        self.lineEdit_receiver_id.setPlaceholderText('e.g. ESP32-RX-01' if en else '例如 ESP32-RX-01')
        self.lineEdit_router_id.setPlaceholderText('e.g. AP-01' if en else '例如 AP-01')
        self.lineEdit_sender_id.setPlaceholderText('e.g. ESP32-TX-01 (optional)' if en else '例如 ESP32-TX-01（可选）')
        self.lineEdit_target_mac.setPlaceholderText('aa:bb:cc:dd:ee:ff')
        self.refresh_baseline_status()
        self.doubleSpinBox_tx_rx_distance.setSuffix(' m')
        collecting = self.pushButton_collect_start.text() in {'停止', 'Stop'}
        self.pushButton_collect_start.setText(('Stop' if en else '停止') if collecting else ('Start' if en else '开始'))
        self.pushButton_collect_clean.setText('Clear data' if en else '清空数据')
        self.pushButton_command.setText('Send' if en else '发送')
        if self.comboBox_send_mode.currentText() != 'espnow_research':
            self.set_wifi_state(self.wifi_state)
        serial_connected = self.serial_controller.is_connected()
        self.label_serial_port.setText('COM port' if en else 'COM 端口')
        self.pushButton_serial_refresh.setText('Refresh' if en else '刷新')
        self.pushButton_serial_refresh.setToolTip(
            'Rescan available COM ports.' if en else '重新扫描当前可用的 COM 串口。'
        )
        self.pushButton_serial_connect.setText(
            ('Disconnect' if en else '断开') if serial_connected else
            ('Connect' if en else '连接')
        )
        self.update_serial_connection_ui()
        training = self.pushButton_train_start.text() in {'停止', 'Stop'}
        self.pushButton_train_start.setText(
            ('Stop' if en else '停止') if training else ('Start' if en else '开始')
        )
        self.model_radio_header.setHorizontalHeaderLabels(
            list(g_radio_header_pd.columns.values) if en else
            [RADIO_HEADER_LABELS_ZH.get(name, name) for name in g_radio_header_pd.columns.values]
        )
        status_headers = (['Room status', 'Person status', 'Duration', 'Start time', 'End time']
                          if en else ['房间状态', '人员状态', '持续时间', '开始时间', '结束时间'])
        self.model_status_record.setHorizontalHeaderLabels(status_headers)
        radar_headers = (['Status', 'Threshold', 'Value', 'Maximum', 'Minimum', 'Mean', 'Std. dev.']
                         if en else ['状态', '阈值', '数值', '最大值', '最小值', '平均值', '标准差'])
        self.model_radar_data_room.setHorizontalHeaderLabels(radar_headers)
        self.model_radar_data_human.setHorizontalHeaderLabels(radar_headers)
        self.model_evaluate_statistics.setHorizontalHeaderLabels(
            ['Type', 'Count', 'Ratio'] if en else ['类型', '数量', '占比']
        )
        title = 'ESP CSI Collection Tool' if en else 'ESP CSI 采集工具'
        if self.experiment_config:
            title += f" - {self.experiment_config['session_id']} - {self.lineEdit_participant_id.text()} - {self.lineEdit_room_id.text()}"
        self.setWindowTitle(title)
        for row, (zh, en_label) in enumerate([
                ('无人 / 静止', 'Empty / still'), ('无人 / 移动', 'Empty / moving'),
                ('有人 / 静止', 'Occupied / still'), ('有人 / 移动', 'Occupied / moving')]):
            self.model_evaluate_statistics.item(row, 0).setText(self.tr_text(zh, en_label))
        for model in (self.model_radio_header, self.model_status_record, self.model_device_info):
            for row in range(model.rowCount()):
                for column in range(model.columnCount()):
                    item = model.item(row, column)
                    if item:
                        item.setText(self.display_text(item.text()))
        legend = self.graphicsView_eigenvalues.plotItem.legend
        for label, name in zip([entry[1] for entry in legend.items], [
                self.tr_text('漂移', 'Wander'), self.tr_text('漂移人员阈值', 'Wander occupancy threshold'),
                self.tr_text('抖动', 'Jitter'), self.tr_text('抖动移动阈值', 'Jitter movement threshold')]):
            label.setText(name)
        self.dateTimeEdit_statistics_time.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
        self.show_curve_eigenvalue()
        from research_ui import translate_ui
        translate_ui(self)
        from ui_i18n import localize_text
        history = self.textBrowser_log.toPlainText()
        translated = '\n'.join(localize_text(line, self.language) for line in history.split('\n'))
        if history != translated:
            self.textBrowser_log.setPlainText(translated)
        if getattr(self, 'collect_overlay_state', None):
            self.collect_action_label = localize_text(self.collect_action_label, self.language)
            if self.collect_overlay_state == 'countdown':
                self.show_collection_wait()
            elif self.collect_overlay_state == 'collecting':
                self.show_current_collection_trial()

    def checkBox_raw_data_show(self):
        global g_display_raw_data
        g_display_raw_data = self.checkBox_raw_data.isChecked()
        if hasattr(self, 'main_tabs'):
            g_display_raw_data = True
            self.timer_curve_subcarrier.start()
            return

        if hasattr(self, 'main_tabs'):
            self.groupBox_raw_data.show()
        elif self.checkBox_raw_data.isChecked():
            self.groupBox_raw_data.show()
        else:
            self.groupBox_raw_data.hide()
        # Keep the shared RSSI/header refresh active even when the raw plot is
        # hidden.  Collection and receive metadata must not depend on a view
        # checkbox.
        self.timer_curve_subcarrier.start()

        self.save_gui_config(display_raw_data=self.checkBox_raw_data.isChecked())

    def checkBox_radar_model_show(self):
        global g_display_radar_model

        g_display_radar_model = self.checkBox_radar_model.isChecked()
        if hasattr(self, 'main_tabs'):
            g_display_radar_model = True
            from research_ui import update_view_timers
            update_view_timers(self)
            return

        if hasattr(self, 'main_tabs') or self.checkBox_radar_model.isChecked():
            self.groupBox_radar_model.show()
            self.layoutWidget1.show()
            self.groupBox_19.show()
            self.timer_status_record.start()
            self.timer_curve_radar.start()
        else:
            self.groupBox_radar_model.hide()
            self.layoutWidget1.hide()
            self.groupBox_19.hide()
            self.timer_status_record.stop()
            self.timer_curve_radar.stop()

        self.save_gui_config(display_radar_model=self.checkBox_radar_model.isChecked())

    def checkBox_display_eigenvalues_table_show(self):
        global g_display_eigenvalues_table
        g_display_eigenvalues_table = self.checkBox_display_eigenvalues_table.isChecked()

        if self.checkBox_display_eigenvalues_table.isChecked():
            self.tableView_eigenvalues.show()
            self.timer_eigenvalues_table.start()
        else:
            self.tableView_eigenvalues.hide()
            self.timer_eigenvalues_table.stop()

        self.save_gui_config(
            display_eigenvalues_table=self.checkBox_display_eigenvalues_table.isChecked()
        )

    def show_router_auto_connect(self):
        self.save_gui_config(router_auto_connect=self.checkBox_router_auto_connect.isChecked())

    def median_filtering(self, waveform):
        tmp = waveform
        for i in range(1, waveform.shape[0] - 1):
            outliers_count = 0
            for j in range(waveform.shape[1]):
                if ((waveform[i - 1, j] - waveform[i, j] > 2 and waveform[i + 1, j] - waveform[i, j] > 2)
                or (waveform[i - 1, j] - waveform[i, j] < -2 and waveform[i + 1, j] - waveform[i, j] < -2)):
                    outliers_count += 1
                    continue

            if outliers_count > 16:
                for x in range(1, waveform.shape[1] - 1):
                    tmp[i, x] = (waveform[i - 1, x] + waveform[i + 1, x]) / 2
        waveform = tmp

    def show_curve_subcarrier(self):
        if self._last_csi_update_counter == g_csi_update_counter:
            return
        self._last_csi_update_counter = g_csi_update_counter

        count = min(CSI_DISPLAY_MAX_POINTS, g_csi_update_counter - self._preview_start_counter)
        if count <= 0:
            for curve in (*self.curve_subcarrier, self.curve_rssi):
                curve.setData([])
            return
        amplitude = g_csi_amplitude_array[-count:]
        rssi = g_rssi_array[-count:]
        b, a = self._filter_coefficients
        if self.wave_filtering_flag and count > 3 * max(len(a), len(b)):
            amplitude = amplitude.copy()
            self.median_filtering(amplitude)
            amplitude = signal.filtfilt(b, a, amplitude, axis=0)
            rssi = signal.filtfilt(b, a, rssi)

        for i, curve in enumerate(self.curve_subcarrier):
            curve.setData(amplitude[:, i])
        self.curve_rssi.setData(rssi)

        for j in range(g_radio_header_pd.shape[1]):
                cell_value = g_radio_header_pd.iloc[0, j]
                if cell_value is None or (isinstance(cell_value, float) and np.isnan(cell_value)):
                    item = QStandardItem('')
                elif g_radio_header_pd.columns.values[j] in self.tableView_values.keys():
                    try:
                        str_values = self.tableView_values[g_radio_header_pd.columns.values[j]][int(cell_value)]
                        item = QStandardItem(self.display_text(str_values))
                    except (ValueError, TypeError, KeyError):
                        item = QStandardItem(str(cell_value))
                else:
                    # print(j, g_radio_header_pd.columns.values[j])
                    item = QStandardItem(str(cell_value) if cell_value is not None else '')
                self.model_radio_header.setItem(0, j, item)

    def display_text(self, value):
        from ui_i18n import localize_text
        return localize_text(value, self.language)

    def show_curve_subcarrier_filter(self):
        self.wave_filtering_flag = self.checkBox_wave_filtering.isChecked()
        self._last_csi_update_counter = -1
        self.show_curve_subcarrier()

    def show_curve_eigenvalue(self):
        for i in range(RADAR_targetS_LEN):
            self.curve_radar_eigenvalue[i].setData(
                g_radar_eigenvalue_array[:, i])
            self.curve_radar_eigenvalue_threshold[i].setData(
                g_radar_eigenvalue_threshold_array[:, i])

        curve_radar_title = self.display_text(ROOM_STATUS_NAMES[g_radar_status_array[-1,0]]) + ' / ' + self.display_text(HUMAN_STATUS_NAMES[g_radar_status_array[-1,1]])
        self.graphicsView_eigenvalues.setTitle(curve_radar_title)

    def show_eigenvalue_table(self):
        for i in range(g_radar_data_room_pd.shape[0]):
            for j in range(g_radar_data_room_pd.shape[1]):
                # data_str = "%.5f" % 0.01
                # print(f"{g_radar_data_room_pd.iloc[i,j]}, {type(g_radar_data_room_pd.iloc[i,j])}")
                data_str = '%.5f' % g_radar_data_room_pd.iloc[i, j]
                item = QStandardItem(data_str)
                self.model_radar_data_room.setItem(i, j, item)

        for i in range(g_radar_data_human_pd.shape[0]):
            for j in range(g_radar_data_human_pd.shape[1]):
                # print(f"{g_radar_data_human_pd.iloc[i,j]}, {type(g_radar_data_human_pd.iloc[i,j])}")
                data_str = '%.5f' % g_radar_data_human_pd.iloc[i, j]
                item = QStandardItem(data_str)
                self.model_radar_data_human.setItem(i, j, item)

    def show_device_info(self, device_info_series):
        # print(device_info_series)
        for i in range(len(device_info_series)):
            self.model_device_info.setItem(
                i, 0, QStandardItem(DEVICE_INFO_LABELS_ZH.get(
                    device_info_series.index[i], device_info_series.index[i]) if self.language == 'zh' else device_info_series.index[i]))
            self.model_device_info.setItem(
                i, 1, QStandardItem(str(device_info_series.values[i])))
        # self.tableView_device_info.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

    def get_statistic_config(self):
        self.statistic_config['time'] = self.dateTimeEdit_statistics_time.dateTime().toPyDateTime()
        self.statistic_config['mode'] = self.comboBox_statistics_mode.currentData()
        self.statistic_config['auto_update'] = self.checkBox_statistics_auto_update.isChecked()

    def show_statistics_status_record_move(self):
        self.get_statistic_config()

        if self.statistic_config['mode'] == 'day':
            statistic_move_array = np.zeros(24, dtype=np.int32)
            statistic_move_title = datetime.strftime(
                self.statistic_config['time'], '%Y-%m-%d')
            statistic_move_pd = g_move_record_pd[g_move_record_pd['date']
                                                 == self.statistic_config['time'].date()]

            if len(statistic_move_pd):
                statistic_move_hour = statistic_move_pd.groupby(by='hour')[
                    'count'].sum()

                for index, value in statistic_move_hour.items():
                    statistic_move_array[index] = value

        elif self.statistic_config['mode'] == 'hour':
            statistic_move_array = np.zeros(60, dtype=np.int32)
            statistic_move_title = datetime.strftime(
                self.statistic_config['time'], '%Y-%m-%d %H')

            statistic_move_pd = g_move_record_pd[(g_move_record_pd['date'] == self.statistic_config['time'].date()) & (
                g_move_record_pd['hour'] == self.statistic_config['time'].time().hour)]

            if len(statistic_move_pd):
                statistic_move_minute = statistic_move_pd.groupby(by='minute')[
                    'count'].sum()
                for index, value in statistic_move_minute.items():
                    statistic_move_array[index] = value

        elif self.statistic_config['mode'] == 'minute':
            statistic_move_array = np.zeros(60, dtype=np.int32)
            statistic_move_title = datetime.strftime(
                self.statistic_config['time'], '%Y-%m-%d %H:%M')

            statistic_move_pd = g_move_record_pd[(g_move_record_pd['date'] == self.statistic_config['time'].date())
                                                 & (g_move_record_pd['hour'] == self.statistic_config['time'].time().hour)
                                                      & (g_move_record_pd['hour'] == self.statistic_config['time'].time().hour)
                                                 & (g_move_record_pd['hour'] == self.statistic_config['time'].time().hour)
                                                 & (g_move_record_pd['minute'] == self.statistic_config['time'].time().minute)]

            if len(statistic_move_pd):
                statistic_move_second = statistic_move_pd.groupby(by='second')[
                    'count'].sum()
                for index, value in statistic_move_second.items():
                    statistic_move_array[index] = value
        else:
            print(f"fail mode: {self.statistic_config['mode']}")

        try:
            self.graphicsView_status_record.removeItem(self.bg)
        except Exception as e:
            # print(e)
            pass

        try:
            self.bg = pq.BarGraphItem(x=range(
                len(statistic_move_array)), height=statistic_move_array, width=0.3, brush='g')
            self.graphicsView_status_record.addItem(self.bg)

            self.graphicsView_status_record.showGrid(x=True, y=True)
            self.graphicsView_status_record.setXRange(
                0, len(statistic_move_array))
            # print(statistic_move_title)
            self.graphicsView_status_record.setTitle(
                statistic_move_title + self.tr_text('  移动次数', '  Move Count'))
        except Exception as e:
            print(e)

    def show_statistics_status_record(self):
        if self.checkBox_statistics_auto_update.isChecked():
            self.dateTimeEdit_statistics_time.setDateTime(g_current_time)
            self.show_statistics_status_record_move()

        # print(f"g_status_record table: {g_status_record_pd.shape}")

        for i in range(g_status_record_pd.shape[0]):
            for j in range(g_status_record_pd.shape[1]):
                item = QStandardItem(self.display_text(g_status_record_pd.iloc[i, j]))
                self.model_status_record.setItem(i, j, item)

    def show_evaluate_statistics(self):
        if not g_evaluate_statistics_array.sum():
            return

        for i in range(g_evaluate_statistics_array.shape[0]):
            for j in range(g_evaluate_statistics_array.shape[1]):
                row = i * 2 + j

                item = QStandardItem(str(g_evaluate_statistics_array[i][j]))
                self.model_evaluate_statistics.setItem(row, 1, item)

                data_str = '%.2f%%' % (
                    g_evaluate_statistics_array[i][j] * 100 / g_evaluate_statistics_array.sum())
                item = QStandardItem(data_str)
                self.model_evaluate_statistics.setItem(row, 2, item)

    def command_boot(self):
        if not self.serial_controller.is_connected():
            self.timer_boot_command.stop()
            return
        self.boot_command_attempts += 1
        command = f'radar --csi_output_type {self.csi_output_type} --csi_output_format base64'
        self.serial_queue_write.put(command)
        self.command_send_mode()
        if self.experiment_config and self.experiment_config.get('send_interval_ms') is not None:
            self.serial_queue_write.put(
                f"radar --send_data_interval {int(self.experiment_config['send_interval_ms'])}"
            )

        if self.comboBox_send_mode.currentText() == 'espnow_research':
            self.timer_boot_command.stop()
            return
        if (self.boot_command_attempts == 1 and self.checkBox_router_auto_connect.isChecked()
                and len(self.lineEdit_router_ssid.text()) > 0):
            self.command_router_connect()
        elif self.boot_command_attempts == 1 and not self.checkBox_router_auto_connect.isChecked():
            # The board may still be connected from an earlier command in the
            # same power cycle. Make the GUI option authoritative whenever a
            # serial session starts.
            self.serial_queue_write.put('wifi_config --disconnect')
            self.set_wifi_state('disconnected')

        if self.boot_command_attempts >= 3:
            self.timer_boot_command.stop()

    def command_predict_config(self):
        command = (f'radar --predict_someone_sensitivity {self.doubleSpinBox_predict_someone_sensitivity.value()}' +
                   f' --predict_move_sensitivity {self.doubleSpinBox_predict_move_sensitivity.value()}')
        self.serial_queue_write.put(command)
        command = (f'radar --predict_buff_size {self.spinBox_predict_buffer_size.text()}' +
                   f' --predict_outliers_number {self.spinBox_predict_outliers_number.text()}')
        self.serial_queue_write.put(command)

    def set_wifi_state(self, state):
        self.wifi_state = state
        tr = self.tr_text
        active = state in {'connecting', 'connected', 'lost'}
        self.pushButton_router_connect.setText(tr('断开', 'Disconnect') if active else tr('连接', 'Connect'))
        self.pushButton_router_connect.setStyleSheet('color: red;' if active else 'color: black;')
        if state == 'connected':
            rate = self.link_state.get('target_rate_hz', 0)
            message = tr(f'目标 AP：{rate:.1f} Hz', f'Target AP: {rate:.1f} Hz')
            color = 'green' if rate >= 50 else '#b00020'
        else:
            labels = {
                'disconnected': ('Wi-Fi 未连接', 'Wi-Fi disconnected', '#666'),
                'connecting': ('正在连接 Wi-Fi…', 'Connecting to Wi-Fi…', '#666'),
                'lost': ('Wi-Fi 连接已中断', 'Wi-Fi connection lost', '#9a6100'),
                'failed': ('Wi-Fi 连接超时，请检查热点和密码',
                           'Wi-Fi connection timed out. Check the access point and password.', '#b00020'),
            }
            zh, en, color = labels[state]
            message = tr(zh, en)
        self.label_wifi_status.setText(message)
        self.label_wifi_status.setStyleSheet(f'color: {color};')

    def command_router_connect(self):
        if self.wifi_state in {'disconnected', 'failed'}:
            self.set_wifi_state('connecting')
            command = 'wifi_config --ssid ' + self._console_quote(self.lineEdit_router_ssid.text())
            if len(self.lineEdit_router_password.text()) >= 8:
                command += ' --password ' + self._console_quote(self.lineEdit_router_password.text())
            self.serial_queue_write.put(command)
        else:
            self.set_wifi_state('disconnected')
            command = 'ping --abort'
            self.serial_queue_write.put(command)
            command = 'wifi_config --disconnect'
            self.serial_queue_write.put(command)
            time.sleep(3)
            command = 'radar --csi_output_type ' + self.csi_output_type + ' --csi_output_format base64'
            self.serial_queue_write.put(command)

        self.save_wifi_preferences()

    def command_send_mode(self):
        if not self.serial_controller.is_connected():
            return
        mode = self.comboBox_send_mode.currentText().strip()
        if mode != 'espnow_research':
            self.serial_queue_write.put(f'radar --send_mode {mode}')
        else:
            self.show_textBrowser_log(
                'ESP-NOW 研究模式由接收端编译配置启用，不发送运行时 radar --send_mode 命令。')
        self.save_gui_config(send_mode=mode)
        if self.experiment_config:
            self.experiment_config['send_mode'] = mode
            self.refresh_baseline_status()

    def change_send_mode(self, mode):
        self.comboBox_send_mode.setCurrentText(mode)
        self.command_send_mode()

    def command_custom(self):
        command = self.lineEdit_command.text()
        if self.experiment_config and re.search(r'--(?:send_data_interval|csi_output_type)\b', command):
            QMessageBox.warning(
                self, '研究采集',
                '请在实验配置中修改 send_interval_ms 或 csi_output_type，并使用新的 session_id 启动采集。'
            )
            return
        if re.match(r'^wifi_config\s', command.lstrip(), re.I):
            if re.search(r'(?:^|\s)(?:--disconnect|-d)(?=\s|$)', command):
                self.set_wifi_state('disconnected')
            elif re.search(r'(?:^|\s)(?:--ssid|-s)(?=\s|=)', command):
                self.set_wifi_state('connecting')
        self.serial_queue_write.put(command)

    def command_collect_target_start(self):
        if hasattr(self, 'gain_panel') and (self.gain_panel.active or not self.gain_auto_confirmed()):
            return False
        action = self.current_collection_action()
        duration_ms = self.spinBox_collect_duration.value() * 1000
        # Send one acquisition at a time so the configured waiting period can
        # be inserted between every two trials.
        # esp_console treats whitespace as an argument separator, so quote
        # labels such as "stand up" as one firmware argument.
        action_arg = '"' + str(action).replace('"', '\\"') + '"'
        command = (f'radar --collect_number 1' +
                   f' --collect_tagets {action_arg}' +
                   f' --collect_duration {duration_ms}')
        if not self.plan_running:
            self.serial_queue_write.put({'type': 'capture_context', 'context': {
                'paper_id': getattr(self, 'active_paper_id', ''),
                'paper_protocol': getattr(self, 'active_paper_protocol', ''),
                'protocol_id': getattr(self, 'active_paper_protocol', ''),
                'planned_label': action,
                'planned_trial_index': self.collect_current_trial,
            }})
        self.serial_queue_write.put(command)
        return True

    def command_collect_target_stop(self):
        command = 'radar --collect_number 0 --collect_tagets unknown'
        self.serial_queue_write.put(command)

    def position_collect_overlay(self):
        width = min(max(680, self.centralwidget.width() * 5 // 6), self.centralwidget.width() - 24)
        height = min(max(360, self.centralwidget.height() * 3 // 5), self.centralwidget.height() - 24)
        self.collect_overlay.setGeometry(
            (self.centralwidget.width() - width) // 2,
            (self.centralwidget.height() - height) // 2,
            width,
            height,
        )

    def show_collect_overlay(self, state, text):
        self.collect_overlay_state = state
        if state == 'countdown':
            self.collect_overlay.setStyleSheet(
                'QFrame#collect_overlay { background-color: rgba(25, 34, 48, 238); '
                'border: 14px solid #ffcc00; border-radius: 36px; } '
                'QLabel { color: #ffffff; font-size: 78px; font-weight: 900; }'
            )
        else:
            self.collect_overlay.setStyleSheet(
                'QFrame#collect_overlay { background-color: rgba(86, 214, 104, 245); '
                'border: 16px solid #087522; border-radius: 36px; } '
                'QLabel { color: #b00000; font-size: 72px; font-weight: 900; }'
            )
        self.collect_overlay_label.setText(text)
        self.position_collect_overlay()
        self.collect_overlay.show()
        self.collect_overlay.raise_()

    def hide_collect_overlay(self):
        self.collect_overlay_state = None
        self.collect_overlay.hide()

    def set_collect_inputs_enabled(self, enabled):
        if hasattr(self, 'experiment_tabs'):
            # Keep the running experiment visible and its stop button reachable.
            active_page = self.experiment_tabs.currentIndex()
            for index in range(self.experiment_tabs.count()):
                self.experiment_tabs.setTabEnabled(index, enabled or index == active_page)
        for widget in (
            self.lineEdit_participant_id, self.lineEdit_room_id, self.lineEdit_receiver_id,
            self.lineEdit_router_id, self.lineEdit_sender_id, self.lineEdit_target_mac,
            self.pushButton_use_current_mac, self.pushButton_static_baseline,
            self.pushButton_empty_room,
            self.comboBox_collect_target, self.timeEdit_collect_delay,
            self.spinBox_collect_duration, self.spinBox_collect_number,
            self.checkBox_complex_csi, self.comboBox_send_mode,
            self.pushButton_new_experiment, self.pushButton_load_experiment,
            self.pushButton_save_experiment, self.pushButton_choose_data_root,
            self.lineEdit_data_root,
            self.lineEdit_session_id, self.pushButton_collect_clean,
            self.comboBox_plan_condition, self.spinBox_plan_groups,
            self.spinBox_plan_repeats, self.spinBox_plan_duration,
            self.spinBox_plan_rest, self.spinBox_plan_seed, self.pushButton_plan_generate,
        ):
            widget.setEnabled(enabled)
        self.pushButton_empty_room.setEnabled(enabled)
        if enabled and self.experiment_config:
            self.pushButton_collect_clean.setEnabled(False)

    def selected_collection_action(self):
        return self.comboBox_collect_target.currentData(Qt.UserRole + 1) or 'unknown'

    def selected_calibration_role(self):
        return self.comboBox_collect_target.currentData(Qt.UserRole + 2) or 'activity'

    def current_collection_action(self):
        return self.collection_action_override or self.selected_collection_action()

    def current_calibration_role(self):
        return self.collection_role_override or self.selected_calibration_role()

    def collection_item_changed(self):
        self.collection_action_override = None
        self.collection_role_override = None
        self.collection_label_override = None
        self.update_physics_capture_config()

    def update_physics_capture_config(self):
        enabled = self.checkBox_complex_csi.isChecked()
        role = self.current_calibration_role()
        if self.experiment_config is not None:
            self.experiment_config['complex_csi_enabled'] = enabled
            self.experiment_config['csi_component_order'] = 'imag_real_interleaved'
            self.experiment_config['channel_filter_enabled'] = False
            self.experiment_config['csi_scale_shift'] = 0
            self.experiment_config['calibration_role'] = role
        self.serial_queue_write.put({
            'type': 'update_physics_capture',
            'complex_csi_enabled': enabled,
            'calibration_role': role,
        })
        self.save_gui_config(
            complex_csi_enabled=enabled,
            calibration_role=self.selected_calibration_role(),
            collect_action=self.selected_collection_action(),
            collection_item=self.comboBox_collect_target.currentData() or 'unknown',
        )

    def apply_collection_metadata(self):
        participant_id = self.lineEdit_participant_id.text().strip()
        session_id = self.lineEdit_session_id.text().strip()
        room_id = self.lineEdit_room_id.text().strip()
        receiver_id = self.lineEdit_receiver_id.text().strip()
        router_id = self.lineEdit_router_id.text().strip()
        sender_id = self.lineEdit_sender_id.text().strip()
        try:
            target_mac = normalize_mac(self.lineEdit_target_mac.text())
        except ValueError as exc:
            QMessageBox.warning(self, '目标 MAC 格式错误', str(exc))
            return False
        tx_rx_distance = round(float(self.doubleSpinBox_tx_rx_distance.value()), 2)
        if not participant_id or not session_id or not room_id or not receiver_id or not router_id or not target_mac:
            QMessageBox.warning(
                self, '采集标签缺失',
                '请输入人员、session、地点、接收设备、路由器标签和目标发送 MAC 后再开始采集。')
            return False
        if tx_rx_distance <= 0:
            QMessageBox.warning(self, '距离未设置', '请输入发射端与接收端之间的直线距离，必须大于 0 米。')
            return False
        compact_id = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
        if (not compact_id.fullmatch(participant_id) or not compact_id.fullmatch(room_id)
                or not compact_id.fullmatch(receiver_id) or not compact_id.fullmatch(router_id)
                or (sender_id and not compact_id.fullmatch(sender_id))):
            QMessageBox.warning(
                self, '采集标签格式错误',
                "人员、地点和设备标签只能包含英文字母、数字、'.'、'_'、'-'，最长 64 个字符。"
            )
            return False
        if self.experiment_config:
            if session_id != str(self.experiment_config.get('session_id', '')):
                QMessageBox.warning(
                    self, 'session 已改变',
                    '请点击“新建实验”创建新的 session，不要在当前 session 中途改编号。')
                return False
            old_participant = str(self.experiment_config.get('participant_id', ''))
            old_room = str(self.experiment_config.get('room_id', ''))
            old_receiver = str(self.experiment_config.get('receiver_id', ''))
            old_router = str(self.experiment_config.get('router_id', ''))
            old_sender = str(self.experiment_config.get('sender_id', ''))
            old_target_mac = str(self.experiment_config.get('target_mac', ''))
            old_distance = round(float(self.experiment_config.get('distance_m', 0) or 0), 2)
            if (participant_id != old_participant or room_id != old_room
                    or receiver_id != old_receiver or router_id != old_router
                    or sender_id != old_sender or target_mac != old_target_mac
                    or tx_rx_distance != old_distance):
                updated_config = dict(self.experiment_config)
                updated_config['participant_id'] = participant_id
                updated_config['room_id'] = room_id
                updated_config['receiver_id'] = receiver_id
                updated_config['router_id'] = router_id
                updated_config['sender_id'] = sender_id
                updated_config['target_mac'] = target_mac
                updated_config['site_id'] = room_id
                updated_config['device_pair_id'] = f"{receiver_id}__{sender_id or router_id}"
                updated_config['distance_m'] = tx_rx_distance
                updated_config['date'] = datetime.now().strftime('%Y-%m-%d')
                try:
                    ExperimentLedger(
                        Path(self.data_root) / room_id / updated_config['date'], updated_config
                    )
                except Exception as e:
                    QMessageBox.warning(
                        self, '采集标签冲突',
                        f'当前会话不能使用这组人员/地点标签：\n{e}\n\n请更换 session_id 后重新启动。'
                    )
                    return False
                updated_config['config_source'] = 'GUI participant/room override'
                updated_config['config_sha256'] = ''
                self.experiment_config.update(updated_config)
                self.setWindowTitle(
                    f"ESP CSI 研究采集 - {self.experiment_config['session_id']} - "
                    f"{participant_id} - {room_id} - {receiver_id}"
                )
        self.serial_queue_write.put({
            'type': 'update_collection_metadata',
            'participant_id': participant_id,
            'room_id': room_id,
            'receiver_id': receiver_id,
            'router_id': router_id,
            'sender_id': sender_id,
            'target_mac': target_mac,
            'send_mode': self.comboBox_send_mode.currentText(),
            'distance_m': tx_rx_distance,
            'complex_csi_enabled': self.checkBox_complex_csi.isChecked(),
            'calibration_role': self.current_calibration_role(),
        })
        try:
            self.save_gui_config(participant_id=participant_id, room_id=room_id,
                                 receiver_id=receiver_id, router_id=router_id,
                                 sender_id=sender_id, target_mac=target_mac,
                                 session_id=session_id, distance_m=tx_rx_distance,
                                 data_root=self.data_root)
        except Exception as e:
            self.show_textBrowser_log(f'<font color="yellow">无法保存人员/地点默认值：{e}</font>')
        return True

    def _persist_current_experiment_config(self):
        if not self.experiment_config or not self.experiment_config_path:
            return
        config = self._config_from_ui()
        path = Path(self.experiment_config_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
        config = load_experiment_config(path)
        config['data_root'] = self.data_root
        self.experiment_config = config
        self.serial_controller.experiment_config = config
        self.serial_controller.data_root = str(self.data_root)

    def collect_delay_tick(self):
        self.collect_delay_remaining -= 1
        if self.collect_delay_remaining <= 0:
            self.timer_collect_delay.stop()
            self.begin_current_collection_trial()
            return
        self.show_collection_wait()

    def start_collection_wait(self, delay_override=None):
        self.collect_delay_remaining = self.collect_saved_delay if delay_override is None else int(delay_override)
        if self.collect_delay_remaining <= 0:
            self.begin_current_collection_trial()
            return
        self.show_collection_wait()
        self.timer_collect_delay.start()

    def show_collection_wait(self):
        if self.language == 'en':
            text = (f'GET READY: {self.collect_action_label}\n'
                    f'TRIAL {self.collect_current_trial}/{self.collect_total_trials}\n'
                    f'{self.collect_delay_remaining} s')
        else:
            text = (f'准备采集：{self.collect_action_label}\n'
                    f'第 {self.collect_current_trial}/{self.collect_total_trials} 次\n'
                    f'{self.collect_delay_remaining} s')
        self.show_collect_overlay('countdown', text)

    def begin_current_collection_trial(self):
        self.trial_command_monotonic = time.monotonic()
        if not self.command_collect_target_start():
            self.finish_collection(send_stop=False)
            return
        self.spinBox_collect_number.setStyleSheet('color: red')
        self.timeEdit_collect_delay.setStyleSheet('color: black')
        self.collect_duration_remaining = self.spinBox_collect_duration.value()
        self.show_current_collection_trial()
        self.timer_collect_duration.start()

    def show_current_collection_trial(self):
        if self.language == 'en':
            text = (f'RECORDING: {self.collect_action_label}\n'
                    f'TRIAL {self.collect_current_trial}/{self.collect_total_trials}\n'
                    f'{self.collect_duration_remaining} s')
        else:
            text = (f'正在采集：{self.collect_action_label}\n'
                    f'第 {self.collect_current_trial}/{self.collect_total_trials} 次\n'
                    f'剩余 {self.collect_duration_remaining} s')
        if self.plan_running and self.active_capture_plan.duration_s == 10:
            elapsed = 10 - self.collect_duration_remaining
            if self.current_collection_action() == 'static':
                cue = self.tr_text('全程保持站立静止', 'REMAIN STANDING STILL')
            elif elapsed < 3:
                cue = self.tr_text('保持起始姿态', 'HOLD STARTING POSTURE')
            elif elapsed < 6:
                cue = self.tr_text('执行动作', 'PERFORM ACTION')
            else:
                cue = self.tr_text('保持结束姿态', 'HOLD ENDING POSTURE')
            text += '\n' + cue
        self.show_collect_overlay('collecting', text)

    def collect_duration_tick(self):
        self.collect_duration_remaining -= 1
        if self.plan_running and self.active_capture_plan.duration_s == 10:
            elapsed = 10 - self.collect_duration_remaining
            if elapsed in {3, 6}:
                self.serial_queue_write.put({
                    'type': 'capture_event', 'event': 'action_cue' if elapsed == 3 else 'hold_cue',
                    'host_unix_ms': int(time.time() * 1000), 'host_monotonic_ns': time.monotonic_ns(),
                    'planned_label': self.current_collection_action(),
                    'cue_instruction': ('remain_standing_still' if self.current_collection_action() == 'static'
                                        else 'perform_action' if elapsed == 3 else 'hold_ending_posture'),
                    'planned_trial_index': self.collect_current_trial})
        if self.collect_duration_remaining <= 0:
            self.timer_collect_duration.stop()
            self.collect_trial_finished()
            return
        self.show_current_collection_trial()

    def collect_trial_finished(self):
        self.command_collect_target_stop()
        self.hide_collect_overlay()
        if self.plan_running:
            self.plan_waiting_result = True
            index = self.collect_current_trial
            self.label_plan_summary.setText(self.display_text(f'正在等待第 {index} 段落盘与质量确认…'))
            if index in self.plan_results:
                self.confirm_plan_trial(self.plan_results.pop(index))
            else:
                QTimer.singleShot(7000, lambda: self.plan_confirmation_timeout(index))
            return
        if self.collect_current_trial < self.collect_total_trials:
            self.collect_current_trial += 1
            self.start_collection_wait()
            return
        self.finish_collection(send_stop=False)

    def plan_confirmation_timeout(self, index):
        if self.plan_running and self.plan_waiting_result and self.collect_current_trial == index:
            self.finish_collection(send_stop=True)
            self.label_plan_summary.setText(self.display_text(f'第 {index} 段保存确认超时，计划已停止。请检查文件后另建补采 session。'))

    def confirm_plan_trial(self, result):
        if not self.plan_running or not self.plan_waiting_result:
            return
        self.plan_waiting_result = False
        if result.get('status') != 'complete' or result.get('quality_flag') == 'invalid':
            self.finish_collection(send_stop=True)
            self.label_plan_summary.setText(self.display_text('本段质量未通过，计划已停止；保留原文件，另建补采 session 并登记原因。'))
            return
        if self.plan_item_index + 1 < len(self.plan_items):
            self.plan_item_index += 1
            self._apply_plan_item(self.plan_items[self.plan_item_index])
            self.start_collection_wait(self.active_capture_plan.rest_s)
        else:
            self.plan_running = False
            self.finish_collection(send_stop=False)
            self.label_plan_summary.setText(self.display_text('计划全部完成并收到逐段保存确认。请检查质量清单并备份 data 与 log。'))

    def finish_collection(self, send_stop=True):
        self.timer_collect_delay.stop()
        self.timer_collect_duration.stop()
        if send_stop:
            if self.plan_running:
                self.serial_queue_write.put({'type': 'capture_context', 'context': {
                    'operator_pause': True,
                    'deviation_reason': 'operator_stopped_plan',
                }})
            self.command_collect_target_stop()
        self.hide_collect_overlay()
        self.spinBox_collect_number.setValue(self.collect_saved_number)
        if self._baseline_saved_duration is not None:
            if self.collection_role_override == 'empty_room_reference':
                self.timeEdit_collect_delay.setValue(3)
                self.spinBox_collect_duration.setValue(3)
            else:
                self.spinBox_collect_duration.setValue(self._baseline_saved_duration)
            self._baseline_saved_duration = None
        if self.collection_role_override != 'empty_room_reference':
            self.timeEdit_collect_delay.setValue(self.collect_saved_delay)
        self.spinBox_collect_number.setStyleSheet('color: black')
        self.timeEdit_collect_delay.setStyleSheet('color: black')
        self.pushButton_collect_start.setStyleSheet('color: black')
        self.pushButton_collect_start.setText(self.tr_text('开始', 'Start'))
        self.set_collect_inputs_enabled(True)
        self.pushButton_empty_room.setEnabled(True)
        self.pushButton_static_baseline.setEnabled(True)
        self.collection_action_override = None
        self.collection_role_override = None
        self.collection_label_override = None
        self.plan_running = False
        self.plan_waiting_result = False
        if self.plan_saved_duration is not None:
            self.spinBox_collect_duration.setValue(self.plan_saved_duration)
            self.plan_saved_duration = None
        self.plan_item_index = -1
        self.collect_total_trials = 0
        self.collect_current_trial = 0
        self.pushButton_plan_start.setText(self.tr_text('开始计划采集', 'Start plan'))
        self.pushButton_plan_start.setEnabled(True)
        self.pushButton_collect_start.setEnabled(True)
        self.update_physics_capture_config()
        QTimer.singleShot(1500, self.refresh_baseline_status)

    def pushButton_collect_show(self):
        if self.pushButton_collect_start.text() in {'开始', 'Start'}:
            if hasattr(self, 'gain_panel') and (self.gain_panel.active or not self.gain_auto_confirmed()):
                return
            if self.experiment_config is None:
                QMessageBox.warning(
                    self, self.tr_text('需要实验 session', 'Experiment session required'),
                    self.tr_text('请先点击“新建实验”或“加载配置”，再开始正式采集。',
                                 'Create or load an experiment session before formal collection.'))
                return
            no_collection_item = (
                self.collection_action_override is None
                and self.comboBox_collect_target.currentIndex() == 0)
            if no_collection_item or self.spinBox_collect_number.value() == 0:
                QMessageBox.warning(self, '采集参数错误', '请选择采集项目，并确认采集次数大于 0。')
                return

            capture_config = acquisition_defaults(dict(self.experiment_config or {}))
            capture_config.update(target_mac=self.lineEdit_target_mac.text().strip().lower(),
                                  send_mode=self.comboBox_send_mode.currentText(),
                                  paper_id=getattr(self, 'active_paper_id', ''),
                                  paper_protocol=getattr(self, 'active_paper_protocol', ''))
            current_link = dict(self.link_state)
            current_link['telemetry_age_s'] = current_link.get('telemetry_age_s', 99) + time.monotonic() - self.link_received_at
            error = preflight_error(capture_config, current_link)
            if error:
                QMessageBox.warning(self, '采集条件未满足', error)
                self._restore_reference_duration_if_not_started()
                return
            self.experiment_config.update(capture_config)
            if not self.apply_collection_metadata():
                self.collection_action_override = None
                self.collection_role_override = None
                self.collection_label_override = None
                self.update_physics_capture_config()
                self._restore_reference_duration_if_not_started()
                return

            if self.experiment_config is not None:
                try:
                    self._persist_current_experiment_config()
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    QMessageBox.warning(self, '配置保存失败', f'无法保存当前 session 配置：{exc}')
                    self._restore_reference_duration_if_not_started()
                    return

            role = self.current_calibration_role()
            if self.experiment_config and role == 'activity' and bool(
                    self.experiment_config.get('require_static_baseline', True)):
                baseline = session_baseline_status(
                    self._session_collection_root(), self.experiment_config)
                if not baseline['ready']:
                    QMessageBox.warning(
                        self, self.tr_text('静态基线未完成', 'Static baseline missing'),
                        self.tr_text(
                            f"请先点击“采集 60 秒人员站立静止基线”。当前状态：{baseline['reason']}",
                            f"Record the 60 s standing-person baseline first. Current status: {baseline['reason']}"))
                    self.refresh_baseline_status()
                    self._restore_reference_duration_if_not_started()
                    return

            self.collect_saved_number = self.spinBox_collect_number.value()
            self.collect_saved_delay = self.timeEdit_collect_delay.value()
            self.collect_total_trials = self.collect_saved_number
            self.collect_current_trial = 1
            self.collect_action_label = self.collection_label_override or self.comboBox_collect_target.currentText()
            self.save_gui_config(
                participant_id=self.lineEdit_participant_id.text().strip(),
                room_id=self.lineEdit_room_id.text().strip(),
                receiver_id=self.lineEdit_receiver_id.text().strip(),
                router_id=self.lineEdit_router_id.text().strip(),
                sender_id=self.lineEdit_sender_id.text().strip(),
                target_mac=self.lineEdit_target_mac.text().strip().lower(),
                collection_item=self.comboBox_collect_target.currentData(),
                collect_action=self.selected_collection_action(),
                collect_wait_seconds=self.timeEdit_collect_delay.value(),
                collect_duration_seconds=self.spinBox_collect_duration.value(),
                collect_number=self.spinBox_collect_number.value(),
                distance_m=round(float(self.doubleSpinBox_tx_rx_distance.value()), 2),
                complex_csi_enabled=self.checkBox_complex_csi.isChecked(),
                calibration_role=self.selected_calibration_role(),
            )
            self.pushButton_collect_start.setText(self.tr_text('停止', 'Stop'))
            self.pushButton_collect_start.setStyleSheet('color: red')
            self.timeEdit_collect_delay.setStyleSheet('color: red')
            self.set_collect_inputs_enabled(False)
            self.pushButton_empty_room.setEnabled(False)
            self.pushButton_static_baseline.setEnabled(False)
            self.pushButton_collect_start.setEnabled(True)
            self.start_collection_wait()
        else:
            self.finish_collection(send_stop=True)

    def pushButton_collect_clean_show(self):
        folder_path = 'data'

        message = QMessageBox.warning(
            self, '警告', "将删除 data 目录中的全部文件，是否继续？",
            QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Cancel)
        if message == QMessageBox.Cancel:
            return

        for root, dirs, files in os.walk(folder_path, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))

    def command_train_start(self):
        command = f'radar --train_start'

        if self.checkBox_train_add.isChecked():
            command += ' --train_add'

        self.serial_queue_write.put(command)

    def command_train_stop(self):
        command = 'radar --train_stop'
        self.serial_queue_write.put(command)

    def spinBox_train_duration_show(self):
        time_temp = self.timeEdit_train_duration.time()
        second = time_temp.hour() * 3600 + time_temp.minute() * 60 + time_temp.second()
        if second > 0:
            self.timeEdit_train_duration.setTime(time_temp.addSecs(-1))
            self.timer_train_duration.start()
        else:
            self.timer_train_duration.stop()
            self.command_train_stop()
            self.timeEdit_train_delay.setTime(self.train_delay)
            self.timeEdit_train_duration.setTime(self.train_duration)
            self.timeEdit_train_duration.setStyleSheet('color: black')
            self.pushButton_train_start.setText(self.tr_text('开始', 'Start'))
            self.pushButton_train_start.setStyleSheet('color: black')

    def timeEdit_train_delay_show(self):
        time_temp = self.timeEdit_train_delay.time()
        second = time_temp.hour() * 3600 + time_temp.minute() * 60 + time_temp.second()
        if second > 0:
            self.timeEdit_train_delay.setTime(time_temp.addSecs(-1))
            self.timer_train_delay.start()
        else:
            self.timer_train_delay.stop()
            self.command_train_start()
            self.spinBox_train_duration_show()
            self.timeEdit_train_duration.setStyleSheet('color: red')
            self.timeEdit_train_delay.setStyleSheet('color: black')

    def pushButton_train_show(self):
        if self.pushButton_train_start.text() in {'开始', 'Start'}:
            reply = QMessageBox.question(self, '提示', '环境校准期间必须确保房间内无人，是否继续？',
                                         QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Yes)
            if reply == QMessageBox.Cancel:
                return

            self.train_delay = self.timeEdit_train_delay.time()
            self.train_duration = self.timeEdit_train_duration.time()
            self.pushButton_train_start.setText(self.tr_text('停止', 'Stop'))
            self.pushButton_train_start.setStyleSheet('color: red')
            self.timeEdit_train_delay.setStyleSheet('color: red')

            self.timeEdit_train_delay_show()
        else:
            self.timer_train_delay.stop()
            self.timer_train_duration.stop()
            self.command_train_stop()
            self.timeEdit_train_delay.setTime(self.train_delay)
            self.timeEdit_train_duration.setTime(self.train_duration)
            self.pushButton_train_start.setText(self.tr_text('开始', 'Start'))
            self.pushButton_train_start.setStyleSheet('color: black')

    def comboBox_command_show(self):
        self.lineEdit_command.setText(self.comboBox_command.currentData() or '')

    def show_textBrowser_log(self, str):
        from ui_i18n import localize_text
        if str.startswith('__GAIN__:'):
            self.gain_panel.update_status(str[len('__GAIN__:'):])
            return
        plain = re.sub(r'<[^>]+>', '', str)
        if plain.startswith('__LINK__:'):
            state = json.loads(plain[len('__LINK__:'):])
            previous = self.link_state.get('bssid')
            self.link_state = state
            self.link_received_at = time.monotonic()
            dedicated = state.get('mode') == 'espnow_research'
            if not dedicated and state.get('bssid') and state['bssid'] != previous:
                self.lineEdit_target_mac.setText(state['bssid'])
                self.textBrowser_log.append(localize_text(f"已核验 AP：{state['ssid']} / {state['bssid']}；预览仅显示该来源。", self.language))
            if state.get('bssid') != previous:
                self._preview_start_counter = g_csi_update_counter
                self._last_csi_update_counter = -1
            rate = state.get('target_rate_hz', 0)
            if dedicated:
                self.label_wifi_status.setText(self.tr_text(f'ESP-NOW 目标：{rate:.1f} Hz',
                                                           f'ESP-NOW target: {rate:.1f} Hz'))
                self.label_wifi_status.setStyleSheet('color: green' if rate >= 50 else 'color: #b00020')
            elif self.wifi_state != 'disconnected':
                if state.get('connected'):
                    self.set_wifi_state('connected')
                elif self.wifi_state == 'connected':
                    self.set_wifi_state('lost')
            return
        if plain.startswith('__REJECTED__:'):
            if self.plan_running or self.pushButton_collect_start.text() not in {'开始', 'Start'}:
                self.finish_collection(send_stop=True)
            QMessageBox.warning(self, '采集已停止', plain[len('__REJECTED__:'):])
            return
        if plain.startswith('__QUALITY__:'):
            result = json.loads(plain[len('__QUALITY__:'):])
            self.textBrowser_log.append(localize_text(f"采集质量：{result['quality_status']}；{result['quality_reasons']}；"
                                        + ('请补采该段。' if result.get('needs_retake') else '已保存。'), self.language))
            if self.plan_running and result.get('planned_trial_index') == self.collect_current_trial:
                if self.plan_waiting_result:
                    self.confirm_plan_trial(result)
                else:
                    self.plan_results[self.collect_current_trial] = result
            self.refresh_baseline_status()
            return
        if '__WIFI_IP__' in plain:
            if self.wifi_state != 'disconnected':
                self.set_wifi_state('connected')
                self.textBrowser_log.append(self.tr_text('Wi-Fi 已获取 IP 地址', 'Wi-Fi acquired an IP address'))
            return
        csi_status = re.search(r'__CSI_STATUS__:(\d+):([^:]*):(\d+):(\d+):(\d+):(\d+)', plain)
        if csi_status:
            received = int(csi_status.group(1))
            send_mode = csi_status.group(2)
            null_tx = int(csi_status.group(3))
            null_tx_errors = int(csi_status.group(4))
            null_responses = int(csi_status.group(5))
            wifi_connected = bool(int(csi_status.group(6)))
            if send_mode == 'espnow_research':
                rate = self.link_state.get('target_rate_hz', 0)
                display = self.tr_text(f'ESP-NOW CSI：{received} 帧，目标 {rate:.1f} Hz',
                                       f'ESP-NOW CSI: {received} frames, target {rate:.1f} Hz')
                self.label_wifi_status.setText(display)
            elif not wifi_connected:
                display = self.tr_text('Wi-Fi 未连接，CSI 已停止',
                                       'Wi-Fi disconnected, CSI stopped')
                if self.wifi_state == 'connected':
                    self.set_wifi_state('lost')
            elif received > 0:
                display = self.tr_text(f'CSI 已接收：{received} 帧', f'CSI received: {received} frames')
                if self.wifi_state == 'connected':
                    self.set_wifi_state('connected')
            else:
                display = self.tr_text(
                    'Wi-Fi 已连接，但当前没有 CSI 帧；请检查触发流量/AP 信道',
                    'Wi-Fi connected, but no CSI frames; check trigger traffic/AP channel')
            if wifi_connected and send_mode == 'null_data':
                display += self.tr_text(
                    f'；Null发送={null_tx}，发送失败={null_tx_errors}，响应候选={null_responses}',
                    f'; Null TX={null_tx}, TX errors={null_tx_errors}, response candidates={null_responses}')
            self.textBrowser_log.append(display)
            return
        scan_match = re.search(r'Router, ssid:\s*(.*?), bssid:.*?, channel:\s*(\d+), rssi:\s*(-?\d+)', plain)
        if scan_match:
            ssid = scan_match.group(1).strip()
            channel = int(scan_match.group(2))
            if channel > 14:
                return
            display_ssid = self.tr_text(f'{ssid}（信道 {channel}，{scan_match.group(3)} dBm）', f'{ssid} (ch {channel}, {scan_match.group(3)} dBm)')
            if ssid and self.comboBox_wifi_network.findData(ssid) < 0:
                if self.comboBox_wifi_network.count() == 1 and self.comboBox_wifi_network.itemText(0).startswith(('扫描', '正在', 'Scan', 'Scanning')):
                    self.comboBox_wifi_network.clear()
                self.comboBox_wifi_network.addItem(display_ssid, ssid)
        if 'IP_EVENT_STA_GOT_IP' in plain and self.wifi_state != 'disconnected':
            self.set_wifi_state('connected')
        elif re.search(r'\bwifi_cmd:\s*Wi-Fi connection timed out\b', plain, re.I):
            if self.wifi_state == 'connecting':
                self.set_wifi_state('failed')
        elif self.wifi_state == 'connected' and re.search(r'\bsta disconnected, reason=', plain, re.I):
            self.set_wifi_state('lost')
        self.textBrowser_log.append(localize_text(str, self.language))
        # self.textBrowser_log.moveCursor(self.textBrowser_log.textCursor().End)

    def closeEvent(self, event):
        if self.plan_running:
            self.finish_collection(send_stop=True)
        if self.gain_panel.active:
            self.gain_panel.stop()
        self.save_gui_config(
            participant_id=self.lineEdit_participant_id.text().strip(),
            session_id=self.lineEdit_session_id.text().strip(),
            room_id=self.lineEdit_room_id.text().strip(),
            receiver_id=self.lineEdit_receiver_id.text().strip(),
            collection_item=self.comboBox_collect_target.currentData() or 'unknown',
            collect_action=self.selected_collection_action(),
            collect_wait_seconds=self.timeEdit_collect_delay.value(),
            collect_duration_seconds=self.spinBox_collect_duration.value(),
            collect_number=self.spinBox_collect_number.value(),
            distance_m=round(float(self.doubleSpinBox_tx_rx_distance.value()), 2),
            language=self.language,
            complex_csi_enabled=self.checkBox_complex_csi.isChecked(),
            calibration_role=self.selected_calibration_role(),
            router_id=self.lineEdit_router_id.text().strip(),
            sender_id=self.lineEdit_sender_id.text().strip(),
            target_mac=self.lineEdit_target_mac.text().strip().lower(),
            data_root=self._data_root_config_value(),
        )
        for timer in self.findChildren(QTimer):
            timer.stop()
        if hasattr(self, 'localization_filter'):
            QApplication.instance().removeEventFilter(self.localization_filter)
        self.serial_controller.stop()
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'collect_overlay') and self.collect_overlay.isVisible():
            self.position_collect_overlay()


def csi_data_handle(self, data):
    global g_csi_update_counter
    # Rotate data
    g_csi_amplitude_array[:-1] = g_csi_amplitude_array[1:]
    g_rssi_array[:-1] = g_rssi_array[1:]
    g_radio_header_pd.iloc[1:] = g_radio_header_pd.iloc[:-1]

    csi_raw_data = data['data']
    data_len = int(data['len']) if 'len' in data else len(csi_raw_data)

    # ESP32-S3 reports a 104-byte LLTF frame as 52 interleaved signed
    # 8-bit I/Q samples.  The old 4-byte stride overran after six carriers.
    for i in range(CSI_DATA_COLUMNS):
        idx = csi_vaid_subcarrier_index[i]
        if idx * 2 + 1 >= len(csi_raw_data):
            return
        g_csi_amplitude_array[-1][i] = np.abs(
            complex(csi_raw_data[idx * 2], csi_raw_data[idx * 2 + 1]))

    g_rssi_array[-1] = data['rssi']
    g_radio_header_pd.loc[0] = data[1:len(CSI_DATA_COLUMNS_NAMES)-1]
    g_csi_update_counter += 1
    # print(g_radio_header_pd.loc[0])

    return


def radar_data_handle(self, data):
    g_radar_eigenvalue_array[:-1] = g_radar_eigenvalue_array[1:]
    g_radar_eigenvalue_threshold_array[:-
                                       1] = g_radar_eigenvalue_threshold_array[1:]
    g_radar_status_array[:-1] = g_radar_status_array[1:]

    global g_current_time

    current_time_str = data['timestamp']
    g_current_time = datetime.strptime(
        data['timestamp'], '%Y-%m-%d %H:%M:%S.%f')

    for taget_index in range(RADAR_targetS_LEN):
        g_radar_eigenvalue_array[-1][taget_index] = data[f'waveform_{RADAR_WAVEFORM_NAMES[taget_index]}']
        g_radar_eigenvalue_threshold_array[-1][taget_index] = data[
            f'waveform_{RADAR_WAVEFORM_NAMES[taget_index]}_threshold']
        g_radar_status_array[-1][taget_index] = data[f'{RADAR_targetS_NAMES[taget_index]}_status']

    if g_radar_status_array[-1][0] != g_radar_status_array[-2][0] or g_radar_status_array[-1][1] != g_radar_status_array[-2][1]:
        g_status_record_pd[1:] = g_status_record_pd[:-1]

        g_status_record_pd.loc[0, 'start_time'] = current_time_str
        g_status_record_pd.loc[0, 'room'] = ROOM_STATUS_NAMES[g_radar_status_array[-1][0]]
        g_status_record_pd.loc[0, 'human'] = HUMAN_STATUS_NAMES[g_radar_status_array[-1][1]]

        if len(g_status_record_pd.loc[1, 'start_time']):
            g_status_record_pd.loc[1, 'stop_time'] = current_time_str

    if len(g_status_record_pd.loc[0, 'start_time']):
        temp_time = g_current_time - \
            datetime.strptime(
                g_status_record_pd.loc[0, 'start_time'], '%Y-%m-%d %H:%M:%S.%f')
        g_status_record_pd.loc[0, 'spend_time'] = f'{temp_time}'[:-3]

    if g_radar_status_array[-1][1]:
        index = len(g_move_record_pd)
        g_move_record_pd.loc[index] = [g_current_time.date(), g_current_time.time(
        ).hour, g_current_time.time().minute, g_current_time.time().second, 1]

    g_evaluate_statistics_array[g_radar_status_array[-1,
                                                   0], g_radar_status_array[-1, 1]] += 1
    if (g_radar_eigenvalue_threshold_array[-1, 0] != g_radar_eigenvalue_threshold_array[-2, 0]
        or g_radar_eigenvalue_threshold_array[-1, 1] != g_radar_eigenvalue_threshold_array[-2, 1]):
        self.signal_wareform_threshold.emit()

    if g_display_eigenvalues_table:
        try:
            g_radar_data_room_pd[1:] = g_radar_data_room_pd[:-1]
            g_radar_data_room_pd.loc[0]['status'] = g_radar_status_array[-1, 0]
            g_radar_data_room_pd.loc[0]['threshold'] = g_radar_eigenvalue_threshold_array[-1, 0]
            g_radar_data_room_pd.loc[0]['value'] = g_radar_eigenvalue_array[-1, 0]

            value_buff = g_radar_eigenvalue_array[-10:, 0]
            g_radar_data_room_pd.loc[0]['max'] = np.max(value_buff)
            g_radar_data_room_pd.loc[0]['min'] = np.min(value_buff)
            g_radar_data_room_pd.loc[0]['mean'] = np.mean(value_buff)
            g_radar_data_room_pd.loc[0]['std'] = np.std(value_buff)

            g_radar_data_human_pd[1:] = g_radar_data_human_pd[:-1]
            g_radar_data_human_pd.loc[0]['status'] = g_radar_status_array[-1, 1]
            g_radar_data_human_pd.loc[0]['threshold'] = g_radar_eigenvalue_threshold_array[-1, 1]
            g_radar_data_human_pd.loc[0]['value'] = g_radar_eigenvalue_array[-1, 1]

            value_buff = g_radar_eigenvalue_array[-10:, 1]
            g_radar_data_human_pd.loc[0]['max'] = np.max(value_buff)
            g_radar_data_human_pd.loc[0]['min'] = np.min(value_buff)
            g_radar_data_human_pd.loc[0]['mean'] = np.mean(value_buff)
            g_radar_data_human_pd.loc[0]['std'] = np.std(value_buff)
        except Exception as e:
            print(e)
    return

class DataHandleThread(QThread):
    signal_log_msg = pyqtSignal(str)
    signal_radar_time_domain = pyqtSignal(str)
    signal_exit = pyqtSignal()
    signal_device_info = pyqtSignal(pd.Series)
    signal_wareform_threshold = pyqtSignal()

    def __init__(self, serial_queue_read):
        super().__init__()

        self.serial_queue_read = serial_queue_read
        self.taget_count = 0

    def run(self):
        while True:
            # print(f"g_display_raw_data: {g_display_raw_data}")
            series = self.serial_queue_read.get()
            if series['type'] == 'EXIT_EVENT':
                break
            elif series['type'] == 'DEVICE_INFO':
                g_device_info_series = series.copy()
                self.signal_device_info.emit(series)
                self.signal_log_msg.emit('__WIFI_IP__')
            elif series['type'] == 'CSI_BATCH':
                for row in series['data']:
                    csi_data_handle(self, pd.Series(row))
            elif series['type'] == 'LINK_STATUS':
                self.signal_log_msg.emit('__LINK__:' + series['data'])
            elif series['type'] == 'GAIN_UPDATE':
                self.signal_log_msg.emit('__GAIN__:' + series['data'])
            elif series['type'] == 'COLLECTION_REJECTED':
                self.signal_log_msg.emit('__REJECTED__:' + series['data'])
            elif series['type'] == 'QUALITY_RESULT':
                self.signal_log_msg.emit('__QUALITY__:' + series['data'])
            elif series['type'] == 'CSI_DATA':
                csi_data_handle(self, series)
            elif series['type'] == 'SYSTEM_TELEMETRY':
                received = int(series.get('csi_received', 0))
                send_mode = str(series.get('send_mode', ''))
                null_tx = int(series.get('null_tx_count', 0))
                null_tx_errors = int(series.get('null_tx_error_count', 0))
                null_responses = int(series.get('null_ack_or_response_count', 0))
                wifi_connected = int(series.get('wifi_connected', 0))
                self.signal_log_msg.emit(
                    f'__CSI_STATUS__:{received}:{send_mode}:{null_tx}:{null_tx_errors}:{null_responses}:{wifi_connected}')
            elif series['type'] == 'RADAR_DADA':
                radar_data_handle(self, series)
            elif series['type'] == 'LOG_DATA' and g_display_raw_data:
                if series['tag'] == 'I':
                    color = 'green'
                elif series['tag'] == 'W':
                    color = 'yellow'
                elif series['tag'] == 'E':
                    color = 'red'
                else:
                    color = 'white'

                data = "<font color=\'%s\'>%s (%s) %s <font>" % (
                    color, series['tag'], series['timestamp'], series['data'])
                self.signal_log_msg.emit(data)
            elif series['type'] == 'FAIL_EVENT':
                print(f"Failed: {series['data']}")

                self.signal_exit.emit()
                time.sleep(1)
                sys.exit(0)
            else:
                # print("error: ", series)
                pass

            QApplication.processEvents()

def serial_handle(queue_read, queue_write, port, experiment_config=None, data_root='data'):
    def dated_collection_root(config):
        room_id = str(config.get('room_id', '')).strip()
        capture_date = datetime.now().strftime('%Y-%m-%d')
        return Path(data_root) / room_id / capture_date

    def run_offline(message):
        print(message)
        queue_read.put(pd.Series(
            index=['type', 'tag', 'timestamp', 'data'],
            data=['LOG_DATA', 'W', '离线', message]
        ))
        while True:
            command = queue_write.get()
            if command == 'exit':
                return
            if isinstance(command, dict) and command.get('type') == 'update_collection_metadata':
                continue
            if isinstance(command, dict) and command.get('type') == 'update_physics_capture':
                continue
            if isinstance(command, dict) and command.get('type') == 'capture_context':
                continue
            queue_read.put(pd.Series(
                index=['type', 'tag', 'timestamp', 'data'],
                data=['LOG_DATA', 'W', '离线', f'未连接 ESP32，已忽略命令：{command}']
            ))

    if not port:
        run_offline('当前为离线界面模式；使用 -p COMx 重新启动后可连接 ESP32。')
        return

    try:
        set = serial.Serial(port=port, baudrate=2000000,
                            bytesize=8, parity='N', stopbits=1, timeout=0.1)
    except Exception as e:
        run_offline(f'无法打开串口 {port}：{e}。界面已切换到离线模式。')
        return

    print('串口已打开：', port)

    # Wait a second to let the port initialize
    set.flushInput()

    connection = ConnectionIdentity()
    connection.set_expected_target(str((experiment_config or {}).get('target_mac', '')).lower())
    latest_telemetry = {}
    latest_device_info = {}
    preview_batch = []
    preview_dropped = 0
    last_preview = time.monotonic()
    last_flush = time.monotonic()
    pending_notices = []
    pending_capture = None
    pending_protocol_context = {}

    def notify_capture(series):
        pending_notices.append(series)

    ledger = None
    session_data_root = Path(data_root)
    if experiment_config:
        try:
            experiment_config = acquisition_defaults(experiment_config)
            experiment_config.update(collector_identity_metadata())
            experiment_config['date'] = datetime.now().strftime('%Y-%m-%d')
            session_data_root = dated_collection_root(experiment_config)
            ledger = ExperimentLedger(session_data_root, experiment_config)
            print(f"研究采集已启用：会话={experiment_config['session_id']}，目录={session_data_root}")
        except Exception as e:
            data_series = pd.Series(index=['type', 'data'], data=['FAIL_EVENT', f'Invalid experiment config: {e}'])
            offer_preview(queue_read, data_series)
            set.close()
            return
    else:
        print('警告：兼容采集模式不记录参与者、会话和房间信息，不能用于跨域泛化结论。')
    active_participant_id = str(experiment_config.get('participant_id', 'PERSON')) if experiment_config else 'PERSON'
    active_room_id = str(experiment_config.get('room_id', 'ROOM')) if experiment_config else 'ROOM'
    active_receiver_id = str(experiment_config.get('receiver_id', 'RECEIVER')) if experiment_config else 'RECEIVER'

    run_stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_folder = Path('log') / (f"{experiment_config['session_id']}_{run_stamp}" if experiment_config else run_stamp)
    folder_list = [log_folder, session_data_root]
    for folder in folder_list:
        Path(folder).mkdir(parents=True, exist_ok=True)

    data_valid_list = pd.DataFrame(columns=['type', 'columns_names', 'file_name', 'file_fd', 'file_writer'],
                                   data=[['CSI_DATA', CSI_DATA_COLUMNS_NAMES, str(log_folder / 'csi_data.csv'), None, None],
                                         ['RADAR_DADA', RADAR_DATA_COLUMNS_NAMES, str(log_folder / 'radar_data.csv'), None, None],
                                         ['DEVICE_INFO', DEVICE_INFO_COLUMNS_NAMES, str(log_folder / 'device_info.csv'), None, None],
                                         ['SYSTEM_TELEMETRY', SYSTEM_TELEMETRY_COLUMNS_NAMES, str(log_folder / 'system_telemetry.csv'), None, None]])

    for i in range(len(data_valid_list)):
        fd = open(data_valid_list.at[i, 'file_name'], 'w')
        writer = csv.writer(fd)
        writer.writerow(data_valid_list.at[i, 'columns_names'])
        data_valid_list.at[i, 'file_fd'] = fd
        data_valid_list.at[i, 'file_writer'] = writer

    log_data_writer = open(log_folder / 'log_data.txt', 'w+', encoding='utf-8')
    events_path = log_folder / 'capture_events.jsonl'
    trial_raw_fd = None
    serial_log = open(log_folder / 'serial_stream.redacted.log', 'w', encoding='utf-8')

    def record_event(event_type, **payload):
        event = {
            'event': str(event_type),
            'timestamp_utc': datetime.now().astimezone().isoformat(timespec='milliseconds'),
            **payload,
        }
        with events_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')
        if ledger is not None and ledger.active is not None:
            with ledger.active.csv_path.with_suffix('.events.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')
        return event
    command_count = 0
    raw_line_count = 0
    csi_line_count = 0
    csi_decode_failures = 0
    csi_length_mismatches = 0
    last_diagnostic = time.monotonic()
    taget_last = 'unknown'
    taget_seq_last = 0
    csi_target_data_file_fd = None
    taget_data_writer = None
    current_collect_duration_ms = None

    def close_target_recording(status='complete'):
        nonlocal csi_target_data_file_fd, taget_data_writer, pending_capture, trial_raw_fd
        if trial_raw_fd is not None:
            trial_raw_fd.flush()
            os.fsync(trial_raw_fd.fileno())
            trial_raw_fd.close()
            trial_raw_fd = None
        if csi_target_data_file_fd is not None:
            csi_target_data_file_fd.flush()
            os.fsync(csi_target_data_file_fd.fileno())
            csi_target_data_file_fd.close()
            csi_target_data_file_fd = None
            taget_data_writer = None
        if ledger is not None and ledger.active is not None:
            if ledger.active.protocol_context.get('operator_pause'):
                status = 'aborted'
            ledger.active.protocol_context['actual_stop_ms'] = int(time.time() * 1000)
            record_event('trial_finished', status=status,
                         trial_id=ledger.active.trial_id,
                         planned_trial_index=ledger.active.protocol_context.get('planned_trial_index', ''),
                         quality_pending=True)
            result = ledger.finish(status=status)
            if result:
                record_event('trial_quality', recording_id=result['recording_id'],
                             quality_flag=result['quality_flag'], status=result['status'])
                print(f"recording finalized: {result['recording_id']}, frames={result['frame_count']}, gaps={result['sequence_gap_count']}")
                notify_capture(pd.Series({'type': 'QUALITY_RESULT', 'data': json.dumps(result)}))
            pending_capture = None

    resources_closed = False

    def close_serial_resources(recording_status='aborted'):
        """Close every output exactly once and preserve an auditable partial recording."""
        nonlocal resources_closed
        if resources_closed:
            return
        resources_closed = True
        if gain_recorder is not None:
            gain_recorder.stop('serial_closed')
        close_target_recording(status=recording_status)
        for fd in data_valid_list['file_fd']:
            if fd is not None and not fd.closed:
                fd.flush()
                fd.close()
        if not log_data_writer.closed:
            log_data_writer.flush()
            log_data_writer.close()
        serial_log.flush()
        serial_log.close()
        if set.is_open:
            set.close()

    gain_recorder = None
    gain_recorder = GainRecorder(lambda cmd: set.write((cmd + '\r\n').encode('utf-8')),
        lambda value: notify_capture(pd.Series({'type': 'GAIN_UPDATE', 'data': json.dumps(value)})))
    set.write('restart\r\n'.encode('utf-8'))
    time.sleep(0.01)

    while True:
        now = time.monotonic()
        gain_recorder.tick()
        while pending_notices and offer_preview(queue_read, pending_notices[0]):
            pending_notices.pop(0)
        if pending_capture and now > pending_capture['deadline'] and ledger and ledger.active is None:
            missed = pending_capture
            pending_capture = None
            failed_path = session_data_root / ('no_frames_' + datetime.now().strftime('%H-%M-%S-%f') + '.csv')
            failed_path.write_text(','.join(CSI_DATA_COLUMNS_NAMES) + '\n', encoding='utf-8')
            ledger.config.update(connected_ap_bssid=connection.bssid, connected_ap_ssid=connection.ssid, raw_stream_path=str((log_folder / 'csi_data.csv').resolve()))
            try:
                failed_context = dict(missed.get('protocol_context') or {})
                failed_context.setdefault('planned_label', missed['action'])
                failed_context['actual_start_ms'] = int(time.time() * 1000)
                ledger.begin(failed_path, missed['action'], 'no-frames', missed['duration'],
                             protocol_context=failed_context)
                ledger.active.acquisition_errors.add('no_frames_received_after_start')
                close_target_recording(status='incomplete')
            except RuntimeError as exc:
                notify_capture(pd.Series({'type': 'LOG_DATA', 'tag': 'E', 'timestamp': '', 'data': str(exc)}))
            notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': '开始后未收到动作数据，已记录失败，请补采。'}))
            set.write(b'radar --collect_tagets unknown --collect_number 0\r\n')
        if now - last_flush >= 0.25:
            for fd in data_valid_list['file_fd']:
                fd.flush()
            if csi_target_data_file_fd is not None:
                csi_target_data_file_fd.flush()
            log_data_writer.flush()
            serial_log.flush()
            if trial_raw_fd is not None:
                trial_raw_fd.flush()
            last_flush = now
        if preview_batch and now - last_preview >= 0.1:
            if not offer_preview(queue_read, pd.Series({'type': 'CSI_BATCH', 'data': preview_batch})):
                preview_dropped += len(preview_batch)
            preview_batch = []
            last_preview = now
        if ledger and ledger.active and ledger.active.configured_duration_ms:
            if (datetime.now().astimezone() - ledger.active.started_at).total_seconds() > ledger.active.configured_duration_ms / 1000 + 2:
                ledger.active.acquisition_errors.add('recording_end_timeout')
                notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': '采集数据超时，已保留不完整数据，请补采。'}))
                close_target_recording(status='incomplete')
                set.write(b'radar --collect_tagets unknown --collect_number 0\r\n')
                taget_last = 'unknown'
        try:
            command = queue_write.get_nowait()
        except Empty:
            command = None

        if command is not None:

            if isinstance(command, dict) and command.get('type') in ('gain_start', 'gain_stop'):
                try:
                    if command['type'] == 'gain_stop':
                        gain_recorder.stop()
                    elif pending_capture or (ledger is not None and ledger.active is not None):
                        raise ValueError('动作采集中，不能启动增益实验')
                    else:
                        cfg = command['config']
                        check = acquisition_defaults(dict(experiment_config or {}))
                        check.update(target_mac=cfg.get('target_mac', ''), acquisition_gate_enabled=True)
                        error = preflight_error(check, connection.snapshot())
                        if error:
                            raise ValueError(error)
                        cfg['collector_identity'] = collector_identity_metadata()
                        cfg['device_info'] = latest_device_info
                        cfg['initial_link'] = connection.snapshot()
                        gain_recorder.start(Path(data_root), cfg)
                except (ValueError, OSError) as exc:
                    notify_capture(pd.Series({'type': 'GAIN_UPDATE', 'data': json.dumps(dict(active=gain_recorder.active, error=str(exc)))}))
                continue

            if gain_recorder.active and command != 'exit':
                # Only the gain engine may change the radio during this protocol.
                continue

            if command == 'exit':
                if pending_capture and ledger and ledger.active is None:
                    missed = pending_capture
                    pending_capture = None
                    path = session_data_root / ('cancelled_' + datetime.now().strftime('%H-%M-%S-%f') + '.csv')
                    path.write_text(','.join(CSI_DATA_COLUMNS_NAMES) + '\n', encoding='utf-8')
                    ledger.begin(path, missed['action'], 'cancelled', missed['duration'],
                                 protocol_context=missed.get('protocol_context'))
                close_serial_resources(recording_status='aborted')
                return

            if isinstance(command, dict) and command.get('type') == 'activate_experiment':
                if ledger is not None and ledger.active is not None:
                    offer_preview(queue_read, pd.Series(
                        index=['type', 'tag', 'timestamp', 'data'],
                        data=['LOG_DATA', 'E', '实验配置', 'trial 进行中，不能切换 session。']
                    ))
                    continue
                try:
                    updated_config = acquisition_defaults(command.get('experiment_config') or {})
                    updated_root_base = Path(command.get('data_root') or data_root)
                    updated_config['date'] = datetime.now().strftime('%Y-%m-%d')
                    room_id = str(updated_config.get('room_id', '')).strip()
                    updated_root = updated_root_base / room_id / updated_config['date']
                    updated_ledger = ExperimentLedger(updated_root, updated_config)
                except Exception as exc:
                    ledger = None
                    experiment_config = None
                    notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': f'实验配置未启用：{exc}'}))
                    continue
                data_root = str(updated_root_base)
                experiment_config = updated_config
                connection.set_expected_target(str(updated_config.get('target_mac', '')))
                session_data_root = updated_root
                ledger = updated_ledger
                ledger.telemetry.update(latest_telemetry)
                ledger.note_device_info(latest_device_info)
                active_participant_id = str(updated_config.get('participant_id', '')).strip()
                active_room_id = room_id
                active_receiver_id = str(updated_config.get('receiver_id', '')).strip()
                print(f"研究采集已切换：会话={updated_config.get('session_id', '')}，目录={updated_root}")
                continue

            if isinstance(command, dict) and command.get('type') == 'capture_context':
                context = dict(command.get('context') or {})
                if context.get('operator_pause') and ledger is not None and ledger.active is not None:
                    ledger.active.protocol_context.update(context)
                    ledger.active.acquisition_errors.add('operator_stopped_plan')
                    record_event('trial_context_updated', **context)
                elif context.get('operator_pause') and pending_capture:
                    pending_capture['protocol_context'].update(context)
                    record_event('pending_trial_cancelled', **context)
                else:
                    pending_protocol_context.update(context)
                    record_event('trial_context_received', **context)
                continue

            if isinstance(command, dict) and command.get('type') == 'capture_event':
                record_event(str(command.get('event', 'operator_event')),
                             host_unix_ms=command.get('host_unix_ms'),
                             host_monotonic_ns=command.get('host_monotonic_ns'),
                             planned_trial_index=command.get('planned_trial_index'))
                continue

            if isinstance(command, dict) and command.get('type') == 'update_collection_metadata':
                participant_id = str(command.get('participant_id', '')).strip()
                room_id = str(command.get('room_id', '')).strip()
                receiver_id = str(command.get('receiver_id', '')).strip()
                router_id = str(command.get('router_id', '')).strip()
                sender_id = str(command.get('sender_id', '')).strip()
                target_mac = str(command.get('target_mac', '')).strip().lower()
                try:
                    distance_m = round(float(command.get('distance_m', 0)), 2)
                except (TypeError, ValueError):
                    distance_m = 0.0
                if ledger is None or experiment_config is None:
                    session_data_root = Path(data_root) / room_id / datetime.now().strftime('%Y-%m-%d')
                    session_data_root.mkdir(parents=True, exist_ok=True)
                    active_participant_id = participant_id
                    active_room_id = room_id
                    active_receiver_id = receiver_id
                    print(f'兼容采集标签已更新：人员={participant_id}，地点={room_id}，设备={receiver_id}，目录={session_data_root}')
                    continue
                if ledger.active is not None:
                    offer_preview(queue_read, pd.Series(
                        index=['type', 'tag', 'timestamp', 'data'],
                        data=['LOG_DATA', 'E', '采集', '采集进行中，不能修改人员或地点标签。']
                    ))
                    continue
                try:
                    updated_config = dict(experiment_config)
                    updated_config['participant_id'] = participant_id
                    updated_config['room_id'] = room_id
                    updated_config['receiver_id'] = receiver_id
                    updated_config['router_id'] = router_id
                    updated_config['sender_id'] = sender_id
                    updated_config['target_mac'] = target_mac
                    updated_config['send_mode'] = command.get('send_mode', 'router_ping')
                    updated_config['site_id'] = room_id
                    updated_config['device_pair_id'] = f"{receiver_id}__{sender_id or router_id}"
                    updated_config['distance_m'] = distance_m
                    updated_config['date'] = datetime.now().strftime('%Y-%m-%d')
                    updated_root = dated_collection_root(updated_config)
                    # Re-open the ledger so an existing manifest is checked
                    # before metadata can be used for a new recording.
                    updated_ledger = ExperimentLedger(updated_root, updated_config)
                except Exception as e:
                    ledger = None
                    experiment_config = None
                    notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': f'采集标签未生效：{e}'}))
                    continue
                experiment_config.update(updated_config)
                connection.set_expected_target(target_mac)
                session_data_root = updated_root
                ledger = updated_ledger
                ledger.telemetry.update(latest_telemetry)
                ledger.note_device_info(latest_device_info)
                active_participant_id = participant_id
                active_room_id = room_id
                active_receiver_id = receiver_id
                print(f'采集标签已更新：人员={participant_id}，地点={room_id}，设备={receiver_id}')
                continue

            if isinstance(command, dict) and command.get('type') == 'update_physics_capture':
                if ledger is not None and ledger.active is not None:
                    offer_preview(queue_read, pd.Series(
                        index=['type', 'tag', 'timestamp', 'data'],
                        data=['LOG_DATA', 'E', '物理 CSI', '采集进行中，不能修改复数 CSI 或采集项目。']
                    ))
                    continue
                enabled = bool(command.get('complex_csi_enabled', True))
                role = str(command.get('calibration_role', 'activity'))
                if role not in {'activity', 'empty_room_reference', 'static_reference'}:
                    continue
                if experiment_config is not None:
                    experiment_config['complex_csi_enabled'] = enabled
                    experiment_config['csi_component_order'] = 'imag_real_interleaved'
                    experiment_config['channel_filter_enabled'] = False
                    experiment_config['csi_scale_shift'] = 0
                    experiment_config['calibration_role'] = role
                    if ledger is not None:
                        ledger.update_capture_role(
                            complex_csi_enabled=enabled, calibration_role=role)
                # Disable channel smoothing and manual scaling so the stored
                # I/Q bytes remain suitable for physics-guided processing.
                set.write(b'radar --physics_mode\r\n')
                print(f'物理 CSI 配置已更新：complex={enabled}, role={role}')
                continue

            if not isinstance(command, str):
                record_event('unsupported_command', command_type=type(command).__name__)
                continue

            collect_match = re.search(r'--collect_duration\s+(\d+)', command)
            if collect_match and ledger is None:
                notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': '没有有效实验配置，请重新加载或新建 session。'}))
                continue
            if collect_match and ledger is not None:
                gs = gain_recorder.status
                age = time.monotonic() - getattr(gain_recorder, 'status_received', 0)
                if ledger.config.get('acquisition_gate_enabled', True) and not automatic_gain_ready(gs, age):
                    set.write(b'gain auto\r\n' if gs.get('forced') or gs.get('driver_status') == 2 else b'gain status\r\n')
                    notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': '自动增益状态未核验，请读取增益状态后重试。'}))
                    continue
                error = preflight_error(ledger.config, connection.snapshot())
                if error:
                    notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': error}))
                    continue
            if command.startswith(('wifi_config', 'wifi_scan', 'restart')) and '--info' not in command:
                connection.invalidate()
            if '--send_mode' in command:
                connection.settled_since = time.monotonic()
                connection.target_times.clear()
            if collect_match:
                current_collect_duration_ms = int(collect_match.group(1))
                action_match = re.search(
                    r'--collect_tagets\s+(?:"([^"]*)"|(\S+))\s+--collect_duration',
                    command)
                if action_match:
                    action = action_match.group(1) or action_match.group(2)
                    pending_capture = {
                        'action': action,
                        'duration': current_collect_duration_ms,
                        'deadline': time.monotonic() + current_collect_duration_ms / 1000 + 2,
                        'protocol_context': dict(pending_protocol_context),
                    }
                    pending_protocol_context = {}
                    record_event('trial_command_started', action=action,
                                 duration_ms=current_collect_duration_ms,
                                 **pending_capture['protocol_context'])

            command = command + '\r\n'
            set.write(command.encode('utf-8'))
            command_count += 1
            safe_command = redact_console_password(command)
            print(f'{datetime.now()}, serial write: {safe_command}')
            continue

        try:
            raw_bytes = set.readline()
            host_received_ns = time.monotonic_ns()
            if not raw_bytes:
                if time.monotonic() - last_diagnostic >= 5:
                    diagnostic = (f'串口状态：命令={command_count}，原始行={raw_line_count}，'
                                  f'CSI行={csi_line_count}，解码失败={csi_decode_failures}，'
                                  f'长度不匹配={csi_length_mismatches}')
                    print(diagnostic)
                    log_data_writer.write(diagnostic + '\n')
                    log_data_writer.flush()
                    last_diagnostic = time.monotonic()
                continue
            raw_line_count += 1
            try:
                strings = raw_bytes.decode('utf-8').strip()
            except UnicodeDecodeError:
                strings = raw_bytes.decode('utf-8', errors='replace').strip()
            safe_line = redact_console_password(strings)
            gain_recorder.ingest(safe_line)
            serial_log.write(safe_line + '\n')
            if trial_raw_fd is not None:
                trial_raw_fd.write(safe_line + '\n')
        except Exception as e:
            data_series = pd.Series(index=['type', 'data'],
                                    data=['FAIL_EVENT', f'Failed to read serial: {e}'])
            offer_preview(queue_read, data_series)
            close_serial_resources(recording_status='aborted')
            return

        if not strings:
            continue

        # print(f"fail: {strings}")
        for i in range(len(data_valid_list)):
            index = strings.find(data_valid_list.at[i, 'type'])
            if index >= 0:
                strings = strings[index:]
                # 只取第一行，避免日志信息混入
                first_line_end = strings.find('\n')
                if first_line_end > 0:
                    strings = strings[:first_line_end]
                # 移除可能的回车符
                strings = strings.rstrip('\r')

                csv_reader = csv.reader(StringIO(strings))
                try:
                    data = next(csv_reader)
                except StopIteration:
                    continue

                expected_columns = data_valid_list.at[i, 'columns_names']
                # Accept telemetry emitted by pre-counter firmware while the
                # collector is upgraded; missing Null Data counters are zero.
                if data_valid_list.at[i, 'type'] == 'SYSTEM_TELEMETRY':
                    if len(data) == len(expected_columns) - 4:
                        data.extend(['0', '0', '0', '0'])
                    elif len(data) == len(expected_columns) - 1:
                        # Counter-enabled firmware before wifi_connected was added.
                        data.append('0')
                elif data_valid_list.at[i, 'type'] == 'CSI_DATA' and len(data) == len(expected_columns) - 1:
                    # Legacy firmware did not emit the Wi-Fi driver's rx_seq.
                    data.insert(expected_columns.index('rx_seq'), '')
                elif data_valid_list.at[i, 'type'] == 'DEVICE_INFO' and len(data) == len(expected_columns) - 2:
                    # Firmware before csi-multisite-v1 did not report the
                    # receiver STA MAC or capture-protocol identifier.
                    data.extend(['', 'legacy'])

                if len(data) == len(expected_columns):
                    # 清理 base64 数据字段（最后一个字段），移除可能的日志信息
                    if data_valid_list.at[i, 'type'] == 'CSI_DATA' and len(data) > 0:
                        data_field = data[-1]
                        # 使用正则表达式查找日志模式，只保留 base64 部分
                        log_patterns = [
                            r'->valid_len',
                            r':\s*\d+',  # 冒号后跟数字
                            r'\(\d+\)',  # 括号中的数字
                            r'[DIWE]\s*\(',  # 日志级别
                        ]

                        min_log_start = len(data_field)
                        for pattern in log_patterns:
                            match = re.search(pattern, data_field)
                            if match:
                                min_log_start = min(min_log_start, match.start())

                        # 如果找到日志信息且位置合理（避免误判），只保留 base64 部分
                        if min_log_start < len(data_field) and min_log_start > 10:
                            data[-1] = data_field[:min_log_start]

                    data_series = pd.Series(data, index=expected_columns, dtype=object)

                    if 'timestamp' in data_series.index:
                        try:
                            datetime.strptime(
                                data_series['timestamp'], '%Y-%m-%d %H:%M:%S.%f')
                        except Exception as e:
                            data_series['timestamp'] = datetime.now().strftime(
                                '%Y-%m-%d %H:%M:%S.%f')[:-3]
                            # print(e)

                    # print(data_series)
                    if data_series['type'] == 'CSI_DATA':
                        csi_line_count += 1
                        try:
                            # csi_raw_data = json.loads(data_series['data'])
                            csi_raw_data = base64_decode_bin(
                                data_series['data'])
                            # 如果解码失败返回空列表，跳过这条数据
                            if len(csi_raw_data) == 0:
                                csi_decode_failures += 1
                                print(f"CSI_DATA decode failed, skipping data: {data_series['data'][:50]}...")
                                break
                            if len(csi_raw_data) != int(data_series['len']):
                                csi_length_mismatches += 1
                                # if len(csi_raw_data) != 104 and len(csi_raw_data) != 216 and len(csi_raw_data) != 328 and len(csi_raw_data) != 552:
                                print(
                                    f"CSI_DATA, expected: {data_series['len']}, actual: {len(csi_raw_data)}")
                                break
                        except Exception as e:
                            print(
                                f"json.JSONDecodeError: {e}, data: {data_series['data']}")
                            break

                        data_series['data'] = csi_raw_data
                        gain_recorder.packet(data_series.to_dict())
                        connection.note_csi(data_series.to_dict())

                        if data_series['taget'] != 'unknown':
                            if data_series['taget'] != taget_last or data_series['taget_seq'] != taget_seq_last:
                                close_target_recording(status='complete')
                                try:
                                    action_label = validate_action_label(data_series['taget'])
                                except ValueError as e:
                                    offer_preview(queue_read, pd.Series(index=['type', 'data'], data=['FAIL_EVENT', str(e)]))
                                    close_serial_resources(recording_status='aborted')
                                    return
                                folder = session_data_root
                                folder.mkdir(parents=True, exist_ok=True)

                                capture_time = datetime.now().strftime('%H-%M-%S-%f')[:-3]
                                if experiment_config:
                                    room_id = str(experiment_config.get('room_id', 'ROOM'))
                                    participant_id = str(experiment_config.get('participant_id', 'PERSON'))
                                    receiver_id = str(experiment_config.get('receiver_id', 'RECEIVER'))
                                else:
                                    room_id = active_room_id
                                    participant_id = active_participant_id
                                    receiver_id = active_receiver_id
                                csi_target_data_file_name = folder / (
                                    f"{capture_time}_{room_id}_{participant_id}_{action_label}_"
                                    f"{data_series['taget_seq']}.csv"
                                )
                                print(csi_target_data_file_name)
                                csi_target_data_file_fd = open(
                                    csi_target_data_file_name, 'w+', newline='', encoding='utf-8')
                                taget_data_writer = csv.writer(
                                    csi_target_data_file_fd)
                                taget_data_writer.writerow(data_series.index)
                                if ledger is not None:
                                    try:
                                        ledger.config.update(connected_ap_bssid=connection.bssid, connected_ap_ssid=connection.ssid, raw_stream_path=str((log_folder / 'csi_data.csv').resolve()))
                                        error = preflight_error(ledger.config, connection.snapshot())
                                        if error:
                                            raise RuntimeError(error)
                                        context = dict(pending_capture.get('protocol_context', {}) if pending_capture else {})
                                        context.setdefault('planned_label', action_label)
                                        context.setdefault('planned_trial_index', '')
                                        context['actual_start_ms'] = int(time.time() * 1000)
                                        context['first_frame_host_monotonic_ns'] = host_received_ns
                                        ledger.begin(csi_target_data_file_name, action_label,
                                                     str(data_series['taget_seq']), current_collect_duration_ms,
                                                     protocol_context=context)
                                        trial_raw_fd = open(csi_target_data_file_name.with_suffix('.serial.log'), 'w', encoding='utf-8')
                                        trial_raw_fd.write(safe_line + '\n')
                                        record_event('trial_recording_started', action=action_label, **context)
                                        pending_capture = None
                                    except Exception as exc:
                                        csi_target_data_file_fd.close()
                                        csi_target_data_file_fd = None
                                        taget_data_writer = None
                                        notify_capture(pd.Series({'type': 'COLLECTION_REJECTED', 'data': str(exc)}))
                                        data_valid_list.at[i, 'file_writer'].writerow(data_series.astype(str))
                                        set.write(b'radar --collect_tagets unknown --collect_number 0\r\n')
                                        taget_last = 'unknown'
                                        continue

                            accepted = ledger.add_csi(data_series.to_dict(), host_received_ns, time.monotonic_ns()) if ledger else True
                            if accepted:
                                taget_data_writer.writerow(data_series.astype(str))

                        elif taget_last != 'unknown':
                            close_target_recording(status='complete')

                        taget_last = data_series['taget']
                        taget_seq_last = data_series['taget_seq']

                        expected_mac = connection.source_mac
                        if ((connection.connected or connection.mode == 'espnow_research') and
                                str(data_series['mac']).lower() == expected_mac):
                            preview_batch.append(data_series.to_dict())
                    elif data_series['type'] == 'SYSTEM_TELEMETRY':
                        latest_telemetry = data_series.to_dict()
                        connection.note_telemetry(latest_telemetry)
                        link_status = connection.snapshot()
                        link_status['preview_dropped_frames'] = preview_dropped
                        offer_preview(queue_read, pd.Series({'type': 'LINK_STATUS', 'data': json.dumps(link_status)}))
                        if ledger is not None:
                            ledger.note_telemetry(data_series.to_dict())
                        offer_preview(queue_read, data_series)
                    else:
                        if data_series['type'] == 'DEVICE_INFO':
                            latest_device_info = data_series.to_dict()
                            if ledger is not None:
                                ledger.note_device_info(latest_device_info)
                        offer_preview(queue_read, data_series)

                    data_valid_list.at[i, 'file_writer'].writerow(data_series.astype(str))
                    # Periodic flush above; finalization flushes and fsyncs each trial.
                    break
        else:
            connection.note_log(strings)
            if (ledger and ledger.active and ledger.config.get('send_mode') != 'espnow_research'
                    and connection.bssid != ledger.config.get('target_mac')):
                ledger.active.acquisition_errors.add('connected_ap_changed_or_disconnected')
            strings = re.sub(r'\x1b\[[0-9;]*m', '', strings)
            strings = redact_console_password(strings)
            log_data_writer.writelines(strings + '\n')

            log = re.match(r'.*([DIWE]) \((\d+)\) (.*)', strings, re.I)

            if not log:
                continue

            data_series = pd.Series(index=['type', 'tag', 'timestamp', 'data'],
                                    data=['LOG_DATA', log.group(1), log.group(2), log.group(3)])
            if not queue_read.full():
                offer_preview(queue_read, data_series)


def quit(signum, frame):
    print('Exit the system')
    app = QApplication.instance()
    if app is not None:
        app.quit()
    else:
        sys.exit()


if __name__ == '__main__':
    if sys.version_info < (3, 6):
        print(' Python version should >= 3.6')
        exit()

    parser = argparse.ArgumentParser(
        description='读取串口 CSI 数据并显示图形界面；不指定串口时以离线模式打开界面')
    parser.add_argument('-p', '--port', dest='port', action='store', default=None,
                        help='ESP32 接收端串口，例如 COM3；省略时进入离线界面模式')
    parser.add_argument('-t', '--csi_output_type', dest='csi_output_type', action='store',
                        choices=['LLTF', 'HT_LTF', 'HE_LTF', 'STBC-HT-LTF', 'STBC-HE-LTF'], default='LLTF',
                        help='CSI 输出类型（默认：LLTF）')
    parser.add_argument('--experiment-config', dest='experiment_config', action='store', default=None,
                        help='实验元数据 JSON；启用研究会话清单和单次记录 sidecar')
    parser.add_argument('--data-root', dest='data_root', action='store', default='data',
                        help='采集数据根目录（默认：data）')

    args = parser.parse_args()
    serial_port = args.port
    csi_output_type = args.csi_output_type
    experiment_config = None
    if args.experiment_config:
        try:
            experiment_config = load_experiment_config(args.experiment_config)
            experiment_config['csi_output_type'] = csi_output_type
            experiment_config['collector_sha256'] = sha256_file(Path(__file__).resolve())
        except Exception as e:
            parser.error(str(e))

    serial_queue_read = Queue(maxsize=64)
    serial_queue_write = Queue(maxsize=64)

    signal_key.signal(signal_key.SIGINT, quit)
    signal_key.signal(signal_key.SIGTERM, quit)

    app = QApplication(sys.argv)
    available_font_families = set(QFontDatabase().families())
    for font_family in ('Microsoft YaHei UI', 'Microsoft YaHei', 'SimHei'):
        if font_family in available_font_families:
            app.setFont(QFont(font_family, 9))
            break
    app.setWindowIcon(QIcon('../../../docs/_static/icon.png'))

    serial_controller = SerialConnectionController(
        serial_queue_read, serial_queue_write, csi_output_type,
        experiment_config, args.data_root)
    window = DataGraphicalWindow(
        serial_controller, csi_output_type, experiment_config, args.data_root,
        initial_port=serial_port)
    data_handle_thread = DataHandleThread(serial_queue_read)
    data_handle_thread.signal_device_info.connect(window.show_device_info)
    data_handle_thread.signal_log_msg.connect(window.show_textBrowser_log)
    data_handle_thread.signal_exit.connect(window.close)
    data_handle_thread.start()

    window.show()
    if serial_port:
        window.toggle_serial_connection()
    exit_code = app.exec()

    # Ensure a GUI close, Ctrl+C, or serial failure all produce the same
    # recoverable shutdown path. The serial worker marks any active trial as
    # aborted so partial data remain visible to the session validator.
    serial_controller.stop()
    serial_queue_read.put(pd.Series(index=['type'], data=['EXIT_EVENT']))
    data_handle_thread.wait(2000)
    sys.exit(exit_code)
