"""録音の音声指紋と比較（放送内容が同じかの判定）。

方式（spectral-bits-v1）: Haitsma-Kalker 方式の音声指紋。
- 先頭から compare_seconds + max_offset_seconds を ffmpeg で 8kHz モノラルに復号する。
- 0.256 秒の窓を 0.064 秒ずつずらし、300〜2000Hz を対数間隔の 33 帯域に分けたエネルギーから、
  帯域方向と時間方向の差の符号で 1 フレーム 32 ビットの指紋を作る。
  音量・コーデック・局ごとの音質差に強く、内容が違えばビットはほぼ無相関（一致率 50%）になる。
- 比較は、片方の先頭 compare_seconds を基準に、もう片方を ±max_offset_seconds ずらして
  ビット誤り率（BER）が最小になる位置を探す（局ごとに放送開始のずれ・頭のジングルの差があるため）。
- 最小の位置で約 3 秒ごとのブロックに分け、ブロック BER が block_ber 以下のブロックの割合（一致ブロック率）を出す。
  途中に局ごとの差し替え（CM など）があってもその部分だけが不一致になる。

判定（same）は「一致ブロック率 ≥ min_match_ratio かつ 全体の BER ≤ max_ber かつ 重なり ≥ min_overlap_seconds」。
- 主な基準は一致ブロック率。内容が違えば 1 ブロック（約 1500 ビット）の BER は 0.5 前後に集まり（標準偏差 約 0.013）、
  block_ber（0.30）以下になることは偶然ではまず起きない。同じ内容なら局ごとの音質差があっても 0.1〜0.2 程度。
- 全体の BER は差し替え部分も含むので補助の基準（差し替えが 3 割あっても通る値にしている）。
迷う値は同一としない（安全側）。判定根拠はすべて戻り値に入れる。
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

METHOD = 'spectral-bits-v1'
SAMPLE_RATE = 8000
FRAME = 2048
HOP = 512
FPS = SAMPLE_RATE / HOP           # 15.625 フレーム/秒
N_BANDS = 33
F_MIN, F_MAX = 300.0, 2000.0
BLOCK_FRAMES = 47                 # 約 3 秒


class FingerprintError(RuntimeError):
    pass


@dataclass
class Thresholds:
    compare_seconds: int = 180
    max_offset_seconds: int = 60
    max_ber: float = 0.35
    block_ber: float = 0.30
    min_match_ratio: float = 0.7
    min_overlap_seconds: int = 90


def decode(path: Path, seconds: float) -> np.ndarray:
    """先頭 seconds 秒を 8kHz モノラルの float 配列にする。"""
    r = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-t', str(seconds),
                        '-ac', '1', '-ar', str(SAMPLE_RATE), '-f', 's16le', '-'],
                       capture_output=True, timeout=300)
    if r.returncode != 0:
        raise FingerprintError(f'復号できない: {path}: {r.stderr.decode(errors="replace").strip()[-200:]}')
    return np.frombuffer(r.stdout, dtype='<i2').astype(np.float32) / 32768.0


def _band_matrix() -> np.ndarray:
    freqs = np.fft.rfftfreq(FRAME, 1 / SAMPLE_RATE)
    edges = np.geomspace(F_MIN, F_MAX, N_BANDS + 1)
    m = np.zeros((N_BANDS, len(freqs)), dtype=np.float32)
    for i in range(N_BANDS):
        m[i, (freqs >= edges[i]) & (freqs < edges[i + 1])] = 1.0
    return m


_BANDS = _band_matrix()


def fingerprint(samples: np.ndarray) -> np.ndarray:
    """フレームごとの 32 ビット指紋（uint32 配列）。"""
    if len(samples) < FRAME * 2:
        return np.zeros(0, dtype=np.uint32)
    n = 1 + (len(samples) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    frames = samples[idx] * np.hanning(FRAME).astype(np.float32)
    power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    energy = power @ _BANDS.T                                  # (n, 33)
    d = energy[:, :-1] - energy[:, 1:]                         # 帯域方向の差 (n, 32)
    bits = (d[1:] - d[:-1]) > 0                                # 時間方向の差 (n-1, 32)
    weights = (1 << np.arange(32, dtype=np.uint64)).astype(np.uint64)
    return (bits.astype(np.uint64) @ weights).astype(np.uint32)


def file_fingerprint(path: Path, seconds: float) -> np.ndarray:
    return fingerprint(decode(path, seconds))


def _errors(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.bitwise_count(np.bitwise_xor(a, b)).astype(np.int32)


def compare(fa: np.ndarray, fb: np.ndarray, th: Thresholds) -> dict:
    """fa の先頭 compare_seconds を基準に fb をずらして比べる。判定と根拠を返す。

    offset_seconds は「fb の同じ内容が fa より何秒後ろにあるか」（負なら前）。
    """
    n = min(len(fa), int(th.compare_seconds * FPS))
    a = fa[:n]
    max_off = int(th.max_offset_seconds * FPS)
    min_overlap = int(th.min_overlap_seconds * FPS)
    best = None
    for off in range(-max_off, max_off + 1):
        a0 = max(0, -off)
        b0 = a0 + off
        m = min(n - a0, len(fb) - b0)
        if m < min_overlap or m <= 0:
            continue
        ber = _errors(a[a0:a0 + m], fb[b0:b0 + m]).sum() / (32.0 * m)
        if best is None or ber < best[0]:
            best = (ber, off, a0, b0, m)
    if best is None:
        return {'method': METHOD, 'same': False, 'reason': '比較できる重なりが短すぎる',
                'thresholds': th.__dict__.copy(), 'frames': [int(len(fa)), int(len(fb))]}
    ber, off, a0, b0, m = best
    err = _errors(a[a0:a0 + m], fb[b0:b0 + m])
    blocks = [err[i:i + BLOCK_FRAMES].sum() / (32.0 * len(err[i:i + BLOCK_FRAMES]))
              for i in range(0, m - BLOCK_FRAMES + 1, BLOCK_FRAMES)] or [float(ber)]
    ratio = sum(1 for x in blocks if x <= th.block_ber) / len(blocks)
    overlap = m / FPS
    same = bool(ber <= th.max_ber and ratio >= th.min_match_ratio and overlap >= th.min_overlap_seconds)
    return {
        'method': METHOD, 'same': same,
        'ber': round(float(ber), 4), 'match_ratio': round(float(ratio), 4), 'blocks': len(blocks),
        'offset_seconds': round(off / FPS, 2), 'overlap_seconds': round(overlap, 1),
        'thresholds': th.__dict__.copy(),
    }


def compare_files(pa: Path, pb: Path, th: Thresholds) -> dict:
    seconds = th.compare_seconds + th.max_offset_seconds
    return compare(file_fingerprint(pa, th.compare_seconds), file_fingerprint(pb, seconds), th)
