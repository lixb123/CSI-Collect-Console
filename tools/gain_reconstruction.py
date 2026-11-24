"""Evaluate a frozen predictor on the *same* CSI packet used as its target."""
from __future__ import annotations
import base64
import csv
import json
import ast
import hashlib
from pathlib import Path
import numpy as np


def _features(x, mean, std, omega, phase, bw):
    z = (x - x.mean(axis=1, keepdims=True) - mean) / std
    rff = np.sqrt(2.0 / len(phase)) * np.cos(z @ omega / bw + phase)
    return np.concatenate([z, rff], axis=1)


def evaluate_csv(csv_path: Path, model_path: Path, output: Path | None = None) -> Path:
    model = np.load(model_path, allow_pickle=False)
    required = {'P', 'U', 'L', 'coef', 'intercept', 'mean', 'std', 'omega', 'phase', 'bw'}
    missing = required.difference(model.files)
    if missing:
        raise ValueError(f'冻结模型缺少字段: {sorted(missing)}')
    P, U = model['P'].astype(int), model['U'].astype(int)
    rows = []; rejected = []; states = {}
    with Path(csv_path).open(newline='', encoding='utf-8') as fd:
        for row in csv.DictReader(fd):
            try:
                state_key = (row.get('segment', ''), row.get('requested_agc', ''), row.get('requested_fft', ''))
                states[state_key] = states.get(state_key, 0) + 1
                if (row.get('phase') != 'capture' or row.get('state_verified') != 'True'
                        or row.get('target_match') != 'True'
                        or row.get('agc_gain') != row.get('requested_agc')
                        or row.get('fft_gain') != row.get('requested_fft')
                        or int(row.get('rx_state', '0')) != 0
                        or int(row.get('first_word_invalid', '0')) != 0):
                    raise ValueError('transition/unverified/mismatched/invalid packet')
                if row['data'].lstrip().startswith('['):
                    c = np.asarray(ast.literal_eval(row['data']), dtype=np.float64)
                else:
                    c = np.frombuffer(base64.b64decode(row['data'], validate=True), dtype=np.int8).astype(np.float64)
                if c.size != 104 or not np.all(np.isfinite(c)):
                    raise ValueError('model requires exactly 52 complex LLTF entries')
                h = c[1::2] + 1j * c[0::2]
                y = np.log(np.maximum(np.abs(h), .5))
                x, target = y[P], y[U]
                pred = x @ model['L'] + _features(x[None, :], model['mean'], model['std'],
                    model['omega'], model['phase'], float(model['bw']))[0] @ model['coef'] + model['intercept']
                rows.append(dict(sequence=row.get('sequence', ''), agc_gain=row.get('agc_gain', ''),
                    fft_gain=row.get('fft_gain', ''), segment=row.get('segment', ''),
                    log_mse=float(np.mean((pred-target)**2)),
                    linear_log_mse=float(np.mean((x @ model['L']-target)**2)),
                    relative_magnitude_error=float(np.sum((np.exp(pred)-np.exp(target))**2)/np.sum(np.exp(target)**2)),
                    clipping_component_fraction=float(np.mean((c <= -128) | (c >= 127))),
                    same_packet_target=True, valid=True))
            except (ValueError, KeyError, IndexError) as exc:
                rejected.append(dict(sequence=row.get('sequence', ''),segment=row.get('segment', ''),reason=str(exc)))
    output = Path(output or Path(csv_path).with_name(Path(csv_path).stem + '_same_packet_metrics.json'))
    output.write_text(json.dumps({'protocol': 'same_packet_observed_to_hidden_v1',
        'rows': rows, 'rejected':rejected,
        'mean_log_mse': float(np.mean([r['log_mse'] for r in rows])) if rows else None,
        'model_sha256': hashlib.sha256(Path(model_path).read_bytes()).hexdigest(),
        'source_sha256': hashlib.sha256(Path(csv_path).read_bytes()).hexdigest(),
        'state_packet_counts': [dict(segment=k[0],requested_agc=k[1],requested_fft=k[2],packets=v) for k,v in states.items()],
        'reference': 'same exported packet; not noise-free propagation truth',
        'cross_time_ground_truth_used': False}, indent=2), encoding='utf-8')
    return output


def evaluate_run(source: Path, model_path: Path) -> Path:
    if source.suffix.lower() != '.csv':
        raise ValueError('请选择采集目录中的 csi_data.csv；raw_serial.jsonl 仅作审计日志，不能直接提供同包 CSI 向量')
    return evaluate_csv(source, model_path)
