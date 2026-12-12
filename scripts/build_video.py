#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scenes.json → 1080p/30fps MP4 자동 렌더링 파이프라인

  1) scenes.json 검증 + 나레이션/배지/차트 수치 일치 검사
  2) 각 씬 narration → ElevenLabs TTS (eleven_multilingual_v2, mp3_44100_128, 글자 단위 타임스탬프 포함)
     · 음성 길이를 PCM 샘플 수로 정확히 측정
     · 같은 문장은 .tts_cache/ 에 캐시해서 재실행 시 크레딧을 다시 쓰지 않음
  3) 캐릭터 PNG 준비 (흰 배경이 불투명하게 들어있으면 자동으로 투명 처리)
     · 안경알 2개를 찾아 코받침 아래 부리를 탐지 → 입 벌린(_open) 이미지 자동 생성 (2D 부리 립싱크)
     · 음성 파형(RMS) + 음절 타임스탬프로 프레임별 입 열림/닫힘 계산 → 로컬 HTTP 서버로 제공
  4) Playwright(Chromium)로 templates/scene.html 을 띄워 window.renderAtTime(t, d) 를 30fps 로 호출하며
     프레임을 캡처 → FFmpeg 로 씬별 클립(mp4) 생성 (여러 씬 병렬 렌더링)
  5) 씬 클립 이어붙이기 + 나레이션 트랙 + 배경음악(볼륨 0.08, 무한 루프) 믹싱 → final_video.mp4
  6) 덤: subtitles.srt (자막), chapters.txt (유튜브 챕터), timeline.json

사용 예:
  python scripts/build_video.py episodes/ep01/scenes.json
  python scripts/build_video.py episodes/ep01               # 폴더를 줘도 됨
  python scripts/build_video.py episodes/ep01/scenes.json --no-tts --only 1-3   # API 호출 없이 무음 테스트

환경 변수:
  ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID   (없으면 --no-tts 와 같이 무음으로 진행)
  CHROMIUM_PATH                              (선택) 특정 Chromium 실행 파일 사용
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import hashlib
import http.server
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "scene.html"
CHAR_DIR = ROOT / "assets" / "character"
DEFAULT_BGM = ROOT / "assets" / "bgm" / "calm_bg.mp3"

POSES = ["default", "explain", "point_one", "think", "empathy", "warning", "idea", "greet"]
VISUAL_TYPES = ["bar_chart", "line_chart", "dialogue_compare", "summary_card", "step_flow"]
VISUAL_ALIASES = {
    "bar": "bar_chart", "bar_compare": "bar_chart", "bars": "bar_chart",
    "line": "line_chart", "trend": "line_chart", "line_trend": "line_chart",
    "dialogue": "dialogue_compare", "compare": "dialogue_compare", "vs": "dialogue_compare", "ab_compare": "dialogue_compare",
    "summary": "summary_card", "key_summary": "summary_card", "headline": "summary_card", "title_card": "summary_card",
    "steps": "step_flow", "flow": "step_flow", "step_arrow": "step_flow", "process": "step_flow",
}

SAMPLE_RATE = 44100
ELEVEN_MODEL = "eleven_multilingual_v2"
ELEVEN_FORMAT = "mp3_44100_128"
ELEVEN_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
DEFAULT_VOICE_SETTINGS = {"stability": 0.5, "similarity_boost": 0.75, "style": 0.0, "use_speaker_boost": True, "speed": 1.0}

IN_GHA = os.environ.get("GITHUB_ACTIONS") == "true"


# ---------------------------------------------------------------------------
# 로그
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def warn(msg: str) -> None:
    if IN_GHA:
        print(f"::warning::{msg}", flush=True)
    else:
        print(f"[WARN] {msg}", flush=True)


def fail(msg: str) -> None:
    if IN_GHA:
        print(f"::error::{msg}", flush=True)
    print(f"[ERROR] {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def run(cmd: list[str], quiet: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        print(res.stderr[-4000:], file=sys.stderr)
        fail(f"command failed ({res.returncode}): {' '.join(cmd[:6])} ...")
    elif not quiet:
        print(res.stdout)
    return res


# ---------------------------------------------------------------------------
# 데이터 구조
# ---------------------------------------------------------------------------
@dataclass
class SceneJob:
    index: int                       # 0-based
    scene: dict
    narration: str
    audio_mp3: Path | None = None
    audio_wav: Path | None = None    # lead-in/tail 포함, 프레임 길이에 정확히 맞춘 PCM
    speech_sec: float = 0.0          # 순수 음성 길이
    mouth: list[int] = field(default_factory=list)  # 프레임별 부리 상태 (1 = 벌림, 0 = 다뭄)
    alignment: dict | None = None    # {"characters": [...], "character_start_times_seconds": [...], ...}
    frames: int = 0
    duration: float = 0.0            # 씬 전체 길이 (= frames / fps)
    start: float = 0.0               # 전체 영상 기준 시작 시각
    badge_times: list[float] = field(default_factory=list)
    clip: Path | None = None


# ---------------------------------------------------------------------------
# 1) scenes.json 로드 / 검증
# ---------------------------------------------------------------------------
def resolve_scenes_path(p: str) -> Path:
    path = Path(p)
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if path.is_dir():
        path = path / "scenes.json"
    if not path.exists():
        fail(f"scenes.json 을 찾을 수 없습니다: {path}")
    return path


def load_scenes(path: Path) -> tuple[dict, list[dict]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        fail(f"{path} JSON 문법 오류: {e}")
    if isinstance(doc, list):
        doc = {"scenes": doc}
    scenes = doc.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        fail(f"{path}: 'scenes' 배열이 비어 있거나 없습니다.")
    return doc, scenes


def validate_scenes(scenes: list[dict]) -> list[str]:
    """필수 형식 오류(렌더링 불가)는 errors 로, 나머지는 기본값으로 보정."""
    errors: list[str] = []
    for i, s in enumerate(scenes):
        tag = f"scene #{i + 1}"
        if not isinstance(s, dict):
            errors.append(f"{tag}: 객체가 아닙니다.")
            continue
        if not str(s.get("narration", "")).strip():
            errors.append(f"{tag}: narration 이 비어 있습니다.")
        pose = s.get("character_pose", "default")
        if pose not in POSES:
            warn(f"{tag}: character_pose '{pose}' 는 없는 포즈 → default 로 대체 (가능: {', '.join(POSES)})")
            s["character_pose"] = "default"
        side = s.get("character_side", "left")
        if side not in ("left", "right"):
            warn(f"{tag}: character_side '{side}' → left 로 대체")
            s["character_side"] = "left"
        vt = VISUAL_ALIASES.get(s.get("visual_type", "summary_card"), s.get("visual_type", "summary_card"))
        if vt not in VISUAL_TYPES:
            warn(f"{tag}: visual_type '{vt}' 미지원 → summary_card 로 대체")
            vt = "summary_card"
        s["visual_type"] = vt
        vd = s.get("visual_data") or s.get("chart") or {}
        if not isinstance(vd, dict):
            errors.append(f"{tag}: visual_data 는 객체여야 합니다.")
            vd = {}
        s["visual_data"] = vd
        if vt == "bar_chart" and not vd.get("bars"):
            errors.append(f"{tag}: bar_chart 에는 visual_data.bars 가 필요합니다.")
        if vt == "line_chart" and not vd.get("series"):
            errors.append(f"{tag}: line_chart 에는 visual_data.series 가 필요합니다.")
        if vt == "dialogue_compare" and not (vd.get("a") and vd.get("b")):
            errors.append(f"{tag}: dialogue_compare 에는 visual_data.a / visual_data.b 가 필요합니다.")
        if vt == "step_flow" and not vd.get("steps"):
            errors.append(f"{tag}: step_flow 에는 visual_data.steps 가 필요합니다.")
        badges = s.get("badges") or []
        if not isinstance(badges, list):
            errors.append(f"{tag}: badges 는 배열이어야 합니다.")
            badges = []
        if len(badges) > 3:
            warn(f"{tag}: badges 는 최대 3개 → 앞의 3개만 사용")
        s["badges"] = badges[:3]
    return errors


# ---------------------------------------------------------------------------
# 1-b) 나레이션 ↔ 화면 일치 검사 (숫자 / 배지 키워드)
# ---------------------------------------------------------------------------
NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def norm_num(s: str) -> str:
    s = s.replace(",", "")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def numbers_in(text: str) -> set[str]:
    return {norm_num(m) for m in NUM_RE.findall(str(text))}


def compact(text: str) -> str:
    return re.sub(r"\s+", "", str(text))


def badge_text(b: Any) -> str:
    return b if isinstance(b, str) else str((b or {}).get("text", ""))


def badge_tokens(text: str) -> list[str]:
    toks = []
    for tok in re.split(r"\s+", text.strip()):
        tok = re.sub(r"[\"'“”‘’()\[\]{}<>!?.:;~·…%]", "", tok)
        if tok:
            toks.append(tok)
    return toks


def collect_visual_numbers(vt: str, vd: dict) -> list[tuple[str, str]]:
    """(위치 설명, 숫자 문자열) 목록"""
    out: list[tuple[str, str]] = []

    def add_text(where: str, txt: Any):
        for n in numbers_in(str(txt)):
            out.append((where, n))

    if vt == "bar_chart":
        for b in vd.get("bars", []):
            out.append((f"막대 '{b.get('label', '')}'", norm_num(str(b.get("value", "")))))
            add_text("막대 라벨", b.get("label", ""))
    elif vt == "line_chart":
        for s in vd.get("series", []):
            for v in s.get("values", []):
                out.append((f"꺾은선 '{s.get('name', '')}'", norm_num(str(v))))
            add_text("범례", s.get("name", ""))
        for x in vd.get("x_labels", []):
            add_text("X축 라벨", x)
    elif vt == "dialogue_compare":
        for k in ("a", "b"):
            side = vd.get(k) or {}
            add_text(f"{k.upper()} 라벨", side.get("label", ""))
            for ln in side.get("lines", []):
                add_text(f"{k.upper()} 대사", ln)
    elif vt == "summary_card":
        add_text("요약 헤드라인", vd.get("headline", ""))
        for p in vd.get("points", []):
            add_text("요약 항목", p)
    elif vt == "step_flow":
        for st in vd.get("steps", []):
            if isinstance(st, str):
                add_text("단계", st)
            else:
                add_text("단계 제목", st.get("title", ""))
                add_text("단계 설명", st.get("desc", ""))
    if vd.get("source"):
        add_text("출처", vd["source"])
    return out


def check_consistency(scenes: list[dict]) -> list[str]:
    issues: list[str] = []
    for i, s in enumerate(scenes):
        tag = f"scene #{i + 1}"
        narr = str(s.get("narration", ""))
        narr_nums = numbers_in(narr)
        narr_c = compact(narr).replace(",", "")
        for b in s.get("badges", []):
            bt = badge_text(b)
            for n in numbers_in(bt):
                if n not in narr_nums:
                    issues.append(f"{tag}: 배지 '{bt}' 의 숫자 {n} 이(가) 나레이션에 없습니다.")
            for tok in badge_tokens(bt):
                if tok.replace(",", "") not in narr_c:
                    issues.append(f"{tag}: 배지 '{bt}' 의 단어 '{tok}' 이(가) 나레이션에 그대로 나오지 않습니다.")
        for n in numbers_in(s.get("card_title", "")):
            if n not in narr_nums:
                issues.append(f"{tag}: 카드 제목의 숫자 {n} 이(가) 나레이션에 없습니다.")
        for where, n in collect_visual_numbers(s.get("visual_type", ""), s.get("visual_data") or {}):
            if n and n not in narr_nums:
                issues.append(f"{tag}: {where} 의 수치 {n} 이(가) 나레이션에 없습니다.")
    return issues


# ---------------------------------------------------------------------------
# 2) TTS (ElevenLabs) + 정확한 길이 측정
# ---------------------------------------------------------------------------
def tts_cache_key(text: str, voice_id: str, settings: dict, prev_text: str, next_text: str) -> str:
    payload = json.dumps({
        "t": text, "v": voice_id, "m": ELEVEN_MODEL, "f": ELEVEN_FORMAT,
        "s": settings, "p": prev_text, "n": next_text,
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def elevenlabs_tts(text: str, api_key: str, voice_id: str, settings: dict,
                   prev_text: str, next_text: str) -> tuple[bytes, dict]:
    import requests  # 지연 import (무음 모드에선 불필요)

    url = ELEVEN_URL.format(voice_id=urllib.parse.quote(voice_id, safe=""))
    body: dict[str, Any] = {"text": text, "model_id": ELEVEN_MODEL, "voice_settings": settings}
    if prev_text:
        body["previous_text"] = prev_text
    if next_text:
        body["next_text"] = next_text
    headers = {"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "application/json"}
    delay = 3.0
    last_err = ""
    for attempt in range(1, 7):
        try:
            r = requests.post(url, params={"output_format": ELEVEN_FORMAT}, json=body, headers=headers, timeout=180)
        except requests.RequestException as e:
            last_err = str(e)
        else:
            if r.status_code == 200:
                data = r.json()
                audio = base64.b64decode(data["audio_base64"])
                align = data.get("alignment") or data.get("normalized_alignment") or {}
                return audio, align
            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
            if r.status_code in (400, 401, 402, 403, 404, 422):
                fail(f"ElevenLabs 요청 실패 (재시도 불가) {last_err}")
        warn(f"ElevenLabs 요청 실패 ({attempt}/6) {last_err} → {delay:.0f}초 후 재시도")
        time.sleep(delay)
        delay = min(delay * 2, 60)
    fail(f"ElevenLabs 요청이 계속 실패했습니다: {last_err}")
    raise RuntimeError  # unreachable


def decode_to_wav(src: Path, dst: Path) -> None:
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-ac", "2", "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", str(dst)])


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate())


def write_silence(path: Path, samples: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        chunk = b"\x00\x00\x00\x00" * SAMPLE_RATE
        left = samples
        while left > 0:
            n = min(left, SAMPLE_RATE)
            w.writeframes(chunk[: n * 4])
            left -= n


def fake_alignment(text: str, seconds: float) -> dict:
    chars = list(text)
    n = max(len(chars), 1)
    starts = [seconds * i / n for i in range(n)]
    ends = [seconds * (i + 1) / n for i in range(n)]
    return {"characters": chars, "character_start_times_seconds": starts, "character_end_times_seconds": ends}


def estimate_speech_seconds(text: str, speed: float) -> float:
    # 한국어 TTS 평균 약 9.5자/초(공백 포함, 8,000자 ≈ 14분) 기준 추정
    return max(2.5, len(text) / 9.5 / max(speed, 0.5))


def prepare_audio(jobs: list[SceneJob], doc: dict, work: Path, cache_dir: Path, use_tts: bool) -> None:
    api_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    voice_id = os.environ.get("ELEVENLABS_VOICE_ID", "").strip()
    if use_tts and not (api_key and voice_id):
        warn("ELEVENLABS_API_KEY / ELEVENLABS_VOICE_ID 가 없어 무음(추정 길이)으로 렌더링합니다.")
        use_tts = False
    settings = dict(DEFAULT_VOICE_SETTINGS)
    settings.update(doc.get("voice_settings") or {})
    cache_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = work / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    for j in jobs:
        tag = f"scene #{j.index + 1}"
        if not use_tts:
            secs = estimate_speech_seconds(j.narration, float(settings.get("speed", 1.0)))
            j.speech_sec = secs
            j.alignment = fake_alignment(j.narration, secs)
            j.audio_mp3 = None
            continue
        # 이전/다음 문장(원본 scenes 순서 기준) → 억양 연결 + --only 사용 시에도 같은 캐시 키
        prev_t = j.scene.get("__prev_narration__", "")
        next_t = j.scene.get("__next_narration__", "")
        key = tts_cache_key(j.narration, voice_id, settings, prev_t, next_t)
        mp3 = cache_dir / f"{key}.mp3"
        meta = cache_dir / f"{key}.json"
        if mp3.exists() and meta.exists() and mp3.stat().st_size > 0:
            log(f"{tag}: TTS 캐시 사용 ({key})")
            align = json.loads(meta.read_text(encoding="utf-8"))
        else:
            log(f"{tag}: ElevenLabs TTS 생성 중 ({len(j.narration)}자)")
            audio, align = elevenlabs_tts(j.narration, api_key, voice_id, settings, prev_t, next_t)
            mp3.write_bytes(audio)
            meta.write_text(json.dumps(align, ensure_ascii=False), encoding="utf-8")
        raw_wav = audio_dir / f"s{j.index + 1:03d}_raw.wav"
        decode_to_wav(mp3, raw_wav)
        j.audio_mp3 = mp3
        j.speech_sec = wav_seconds(raw_wav)          # PCM 샘플 수 기준 정확한 길이
        j.alignment = align if align.get("characters") else fake_alignment(j.narration, j.speech_sec)
        log(f"{tag}: 음성 길이 {j.speech_sec:.3f}초")


def finalize_scene_audio(j: SceneJob, work: Path, lead: float, fps: int) -> None:
    """lead-in 무음 + 음성 + 꼬리 무음 → 프레임 수에 정확히 맞는 샘플 수의 WAV"""
    total_samples = round(j.frames * SAMPLE_RATE / fps)
    out = work / "audio" / f"s{j.index + 1:03d}.wav"
    if j.audio_mp3 is None:
        write_silence(out, total_samples)
    else:
        raw = work / "audio" / f"s{j.index + 1:03d}_raw.wav"
        lead_samples = round(lead * SAMPLE_RATE)
        with wave.open(str(raw), "rb") as r:
            pcm = r.readframes(r.getnframes())
        body = b"\x00\x00\x00\x00" * lead_samples + pcm
        need = total_samples * 4
        body = body[:need] + b"\x00" * max(0, need - len(body))
        with wave.open(str(out), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(body)
    j.audio_wav = out


# ---------------------------------------------------------------------------
# 2-a) 립싱크: 음성 파형(RMS) + 글자 타임스탬프 → 프레임별 부리 열림/닫힘
# ---------------------------------------------------------------------------
HANGUL_RE = re.compile(r"[가-힣A-Za-z0-9]")


def syllable_start_frames(j: SceneJob, lead: float, fps: int) -> set[int]:
    """한글 한 글자 = 한 음절. ElevenLabs 글자 타임스탬프로 음절이 시작되는 프레임 목록"""
    text, starts, _ = compact_alignment(j.alignment or {})
    out = set()
    for k, ch in enumerate(text):
        if HANGUL_RE.match(ch):
            out.add(int(round((lead + starts[k]) * fps)))
    return out


def mouth_track(j: SceneJob, lead: float, fps: int) -> list[int]:
    """
    1) 프레임(1/fps 초)마다 음성 RMS → dB 를 재서, 이 씬의 잡음 바닥~상위 95% 구간으로 0~1 정규화
    2) 히스테리시스(열림 0.42 이상 / 닫힘 0.28 미만)로 말하는 구간 판정 → 숨 고르는 묵음 구간은 닫힘
    3) 말하는 구간 안에서도 각 음절(한글 한 글자)의 앞 60% 동안만 벌리고 뒤 40% 는 다물어
       '뻐끔뻐끔' 음절 리듬을 만듦
    무음(--no-tts) 모드에서는 글자 타임스탬프만으로 같은 리듬을 만듦
    """
    n = j.frames
    spf = SAMPLE_RATE / fps
    level = [0.0] * n
    if j.audio_mp3 is not None and j.audio_wav is not None:
        import numpy as np

        with wave.open(str(j.audio_wav), "rb") as r:
            pcm = np.frombuffer(r.readframes(r.getnframes()), dtype=np.int16).astype(np.float32)
        mono = pcm.reshape(-1, 2).mean(axis=1) / 32768.0
        dbs = []
        for f in range(n):
            seg = mono[int(round(f * spf)):int(round((f + 1) * spf))]
            rms = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
            dbs.append(20 * math.log10(max(rms, 1e-6)))
        arr = np.array(dbs)
        voiced = arr[arr > -60]
        hi = float(np.percentile(voiced, 95)) if voiced.size else -20.0
        floor = max(float(np.percentile(arr, 10)), hi - 38.0)
        rng = max(hi - floor, 6.0)
        level = [min(1.0, max(0.0, (d - floor) / rng)) for d in dbs]
    else:
        text, starts, ends = compact_alignment(j.alignment or {})
        for k, ch in enumerate(text):
            if not HANGUL_RE.match(ch):
                continue
            f0 = int((lead + starts[k]) * fps)
            f1 = max(f0 + 1, int((lead + ends[k]) * fps))
            for f in range(max(0, f0), min(n, f1 + 1)):
                level[f] = 1.0

    syll = sorted(syllable_start_frames(j, lead, fps))
    # 프레임마다 '현재 음절 안에서 몇 % 지점인지' (음절 = 한글 한 글자)
    phase = [None] * n
    for k, st in enumerate(syll):
        en = syll[k + 1] if k + 1 < len(syll) else st + 5
        en = min(en, st + 9)                     # 쉼표 뒤 긴 쉼 등은 최대 0.3초로 제한
        span = max(en - st, 2)
        for f in range(max(0, st), min(n, st + span)):
            phase[f] = (f - st) / span
    mouth = [0] * n
    is_open = False
    run = 0
    for f in range(n):
        v = level[f]
        if not is_open and v >= 0.42:
            is_open = True
        elif is_open and v < 0.28:
            is_open = False
        m = 1 if is_open else 0
        if m:
            ph = phase[f]
            if ph is not None and ph >= 0.6:      # 음절 뒷부분 40% 는 다물기 → 뻐끔뻐끔 리듬
                m = 0
            elif ph is None and run >= 4:         # 타임스탬프가 없을 때는 4프레임마다 한 번 다물기
                m = 0
        run = run + 1 if m else 0
        mouth[f] = m
    # 1프레임짜리 열림은 깜빡임처럼 보이므로 제거
    for f in range(1, n - 1):
        if mouth[f] == 1 and mouth[f - 1] == 0 and mouth[f + 1] == 0 and level[f] < 0.6:
            mouth[f] = 0
    return mouth


# ---------------------------------------------------------------------------
# 2-b) 배지 등장 시각 / 자막 시각 계산 (타임스탬프 기반)
# ---------------------------------------------------------------------------
def compact_alignment(align: dict) -> tuple[str, list[float], list[float]]:
    chars = align.get("characters") or []
    st = align.get("character_start_times_seconds") or []
    en = align.get("character_end_times_seconds") or []
    s, a, b = [], [], []
    for i, ch in enumerate(chars):
        if ch.isspace():
            continue
        s.append(ch)
        a.append(float(st[i]) if i < len(st) else 0.0)
        b.append(float(en[i]) if i < len(en) else 0.0)
    return "".join(s), a, b


def find_time(align: dict, needle: str, after_pos: int = 0) -> tuple[float | None, int]:
    text, starts, _ = compact_alignment(align)
    needle_c = compact(needle)
    if not needle_c:
        return None, after_pos
    pos = text.find(needle_c, after_pos)
    if pos < 0:
        pos = text.find(needle_c)
    if pos < 0:
        return None, after_pos
    return starts[pos], pos + len(needle_c)


def compute_badge_times(j: SceneJob, lead: float) -> list[float]:
    badges = [badge_text(b) for b in j.scene.get("badges", [])]
    times: list[float | None] = []
    cursor = 0
    for bt in badges:
        t_found = None
        t, pos = find_time(j.alignment or {}, bt, cursor)
        if t is not None:
            t_found, cursor = t, pos
        else:
            # 배지 전체가 그대로 없으면 가장 긴 단어로 위치 찾기
            for tok in sorted(badge_tokens(bt), key=len, reverse=True):
                t, pos = find_time(j.alignment or {}, tok, cursor)
                if t is not None:
                    t_found, cursor = t, pos
                    break
        times.append(None if t_found is None else lead + t_found)
    n = len(badges)
    out: list[float] = []
    for i, t in enumerate(times):
        if t is None:
            frac = 0.28 + 0.5 * (0 if n == 1 else i / (n - 1))
            t = lead + j.speech_sec * frac
        out.append(round(max(0.9, min(t, j.duration - 0.6)), 3))
    return out


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.?!…。])\s+", text.strip())
    out = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        # 너무 긴 문장은 쉼표 기준으로 한 번 더 나눔 (자막 가독성)
        if len(p) > 48 and "," in p:
            chunks, cur = [], ""
            for c in re.split(r"(?<=,)\s+", p):
                if cur and len(cur) + len(c) > 40:
                    chunks.append(cur)
                    cur = c
                else:
                    cur = (cur + " " + c).strip()
            if cur:
                chunks.append(cur)
            out.extend(chunks)
        else:
            out.append(p)
    return out


def srt_time(t: float) -> str:
    ms = int(round(max(t, 0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_chapters(jobs: list[SceneJob]) -> str:
    out, last = [], None
    for j in jobs:
        ch = j.scene.get("chapter") or ""
        if ch and ch != last:
            m, s = divmod(int(j.start), 60)
            out.append(f"{m:02d}:{s:02d} {ch}")
            last = ch
    if out and not out[0].startswith("00:00"):
        out.insert(0, "00:00 시작")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 3) 캐릭터 PNG 준비 (불투명 흰 배경 자동 제거 + 리사이즈)
# ---------------------------------------------------------------------------
def remove_white_background(im):
    """테두리(위/왼/오른쪽)와 연결된 흰색 영역만 투명 처리. 캐릭터 안쪽의 흰 셔츠 등은 보존."""
    import numpy as np
    from PIL import Image, ImageFilter

    arr = np.asarray(im.convert("RGBA")).copy()
    rgb = arr[..., :3].astype(np.int16)
    mn, mx = rgb.min(axis=-1), rgb.max(axis=-1)
    whiteish = (mn >= 236) & ((mx - mn) <= 16)
    h, w = whiteish.shape
    try:
        from scipy import ndimage
        labels, _ = ndimage.label(whiteish)
        border = np.concatenate([labels[0, :], labels[:, 0], labels[:, -1]])
        ids = np.unique(border[border > 0])
        bg = np.isin(labels, ids)
    except ImportError:
        # scipy 가 없으면 PIL flood fill 로 대체 (느리지만 동작)
        from PIL import ImageDraw
        mask_img = Image.fromarray((whiteish * 255).astype(np.uint8), "L").convert("RGB")
        seeds = [(x, 0) for x in range(0, w, 16)] + [(0, y) for y in range(0, h, 16)] + [(w - 1, y) for y in range(0, h, 16)]
        for sx, sy in seeds:
            if mask_img.getpixel((sx, sy)) == (255, 255, 255):
                ImageDraw.floodfill(mask_img, (sx, sy), (255, 0, 0), thresh=0)
        m = np.asarray(mask_img)
        bg = (m[..., 0] == 255) & (m[..., 1] == 0)
    alpha = np.where(bg, 0, 255).astype(np.uint8)
    a_img = Image.fromarray(alpha, "L")
    a_img = a_img.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.9))  # 흰 테두리 잔상 제거 + 부드러운 경계
    arr[..., 3] = np.minimum(arr[..., 3], np.asarray(a_img))
    return Image.fromarray(arr, "RGBA")


# ---------------------------------------------------------------------------
# 3-b) 부리 탐지 + 입 벌린(_open) 이미지 자동 생성
# ---------------------------------------------------------------------------
BEAK_OUTLINE = (0x4A, 0x35, 0x25, 255)   # 일러스트 테두리와 같은 진한 갈색
MOUTH_INSIDE = (0x6E, 0x2B, 0x22, 255)   # 따뜻한 입안
MOUTH_TONGUE = (0xD9, 0x7B, 0x6C, 255)   # 혀
BEAK_OVERRIDES = CHAR_DIR / "beak_overrides.json"   # (선택) 자동 탐지가 틀릴 때 수동 지정


def _beak_color_masks(im):
    """주황/노랑 부리, 회갈색 부리 두 종류의 색 마스크"""
    import numpy as np

    a = np.asarray(im.convert("RGB")).astype(np.float32)
    R, G, B = a[..., 0], a[..., 1], a[..., 2]
    mx, mn = a.max(-1) / 255.0, a.min(-1) / 255.0
    v = mx
    s = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    d = (mx - mn) * 255.0 + 1e-6
    am = a.argmax(-1)
    h = np.where(am == 0, ((G - B) / d) % 6, np.where(am == 1, (B - R) / d + 2, (R - G) / d + 4)) * 60
    orange = (h > 28) & (h < 50) & (s > 0.42) & (v > 0.68)
    gray = ((R - G) < 38) & ((G - B) > 12) & ((G - B) < 48) & (v > 0.40) & (v < 0.89) & (s > 0.13) & (s < 0.45)
    return orange, gray


def _find_glasses(im):
    """허프 원 변환으로 동그란 안경알 2개(크기 비슷, 가로로 나란함)를 찾는다 → ((x,y,r), (x,y,r)) 왼→오"""
    import cv2
    import numpy as np

    W, H = im.size
    g = cv2.medianBlur(cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2GRAY), 5)
    for p2 in (45, 40, 35, 30, 26):
        cs = cv2.HoughCircles(g, cv2.HOUGH_GRADIENT, dp=1.2, minDist=int(W * 0.09), param1=120, param2=p2,
                              minRadius=int(W * 0.05), maxRadius=int(W * 0.095))
        if cs is None:
            continue
        cs = cs[0][:12]
        best = None
        for i in range(len(cs)):
            for k in range(i + 1, len(cs)):
                (x1, y1, r1), (x2, y2, r2) = cs[i], cs[k]
                r = (r1 + r2) / 2
                if max(r1, r2) / min(r1, r2) > 1.35 or abs(y1 - y2) > 0.6 * r:
                    continue
                if not (1.8 * r <= abs(x1 - x2) <= 3.6 * r) or (y1 + y2) / 2 > H * 0.6:
                    continue
                if best is None or i + k < best[0]:
                    best = (i + k, cs[i], cs[k])
        if best:
            a, b = sorted([best[1], best[2]], key=lambda c: c[0])
            return tuple(map(float, a)), tuple(map(float, b))
    return None


def detect_beak(im, pose: str, src_size: tuple[int, int]):
    """안경 코받침(두 안경알 사이) 바로 아래에서 부리 색 영역을 찾아 (마스크, 머리 기울기) 반환"""
    import numpy as np
    from scipy import ndimage

    W, H = im.size
    orange, gray = _beak_color_masks(im)
    theta = 0.0
    box = None
    if BEAK_OVERRIDES.exists():
        try:
            ov = json.loads(BEAK_OVERRIDES.read_text(encoding="utf-8")).get(pose)
        except json.JSONDecodeError:
            ov = None
        if ov:  # 원본 PNG 좌표 [x0, y0, x1, y1, (기울기 도)]
            sx, sy = W / src_size[0], H / src_size[1]
            box = (int(ov[0] * sx), int(ov[1] * sy), int(ov[2] * sx), int(ov[3] * sy))
            theta = math.radians(ov[4]) if len(ov) > 4 else 0.0
    if box is None:
        gl = _find_glasses(im)
        if gl is None:
            return None
        (x1, y1, r1), (x2, y2, r2) = gl
        r, mx, my = (r1 + r2) / 2, (x1 + x2) / 2, (y1 + y2) / 2
        theta = math.atan2(y2 - y1, x2 - x1)
        box = (int(mx - 0.8 * r), int(my - 0.05 * r), int(mx + 0.8 * r), int(my + 2.0 * r))
    bx0, by0, bx1, by1 = max(0, box[0]), max(0, box[1]), min(W, box[2]), min(H, box[3])
    m = np.zeros((H, W), bool)
    m[by0:by1, bx0:bx1] = (orange | gray)[by0:by1, bx0:bx1]
    m = ndimage.binary_opening(m, np.ones((3, 3)))
    lab, n = ndimage.label(m)
    if n == 0:
        return None
    k = int(np.argmax(ndimage.sum(m, lab, range(1, n + 1)))) + 1
    m = ndimage.binary_fill_holes(ndimage.binary_closing(lab == k, np.ones((7, 7)), iterations=2))
    if m.sum() < (W * H) * 0.0004:
        return None
    return m, theta


def make_open_beak(im, mask, theta: float, ss: int = 4):
    """
    닫힌 부리 이미지 → 입 벌린 이미지.
    윗부리(갈고리)는 그대로 두고, 그 아래에 둥근 입(진한 갈색 테두리 + 입안 + 혀)과
    부리 색의 아래턱(초승달)을 그린 뒤 원래 윗부리를 다시 얹는다. 머리 기울기(theta)만큼 함께 회전.
    """
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    from scipy import ndimage

    im = im.convert("RGBA")
    W, H = im.size
    ys, xs = np.nonzero(mask)
    cx, cy = xs.mean(), ys.mean()
    u = np.array([-math.sin(theta), math.cos(theta)])   # 얼굴 기준 '아래' 방향
    v = np.array([math.cos(theta), math.sin(theta)])    # 얼굴 기준 '오른쪽' 방향
    t = (xs - cx) * u[0] + (ys - cy) * u[1]
    sv = (xs - cx) * v[0] + (ys - cy) * v[1]
    tmin, tmax = float(t.min()), float(t.max())
    L = tmax - tmin
    band = np.abs(t - (tmin + 0.45 * L)) < max(2.0, L * 0.03)
    wmid = float(sv[band].max() - sv[band].min()) if band.any() else float(sv.max() - sv.min())
    low = t > tmin + 0.6 * L
    sc = float(sv[low].mean()) if low.any() else float(sv.mean())
    a = float(np.clip(0.68 * wmid, L * 0.32, L * 0.58))
    b = 0.34 * L
    tc = tmin + 0.92 * L
    lw = max(2.0, L * 0.05)
    beak_col = tuple(int(c) for c in np.median(np.asarray(im)[..., :3][mask], axis=0)) + (255,)

    pad = int(L * 1.6 + 20)
    x0, y0 = int(max(0, cx - pad)), int(max(0, cy - pad))
    x1, y1 = int(min(W, cx + pad)), int(min(H, cy + pad))
    ow, oh = x1 - x0, y1 - y0

    def P(tt, ss_):
        p = np.array([cx, cy]) + u * tt + v * ss_
        return ((p[0] - x0) * ss, (p[1] - y0) * ss)

    def ell(tcen, scen, aa, bb, ph0=0.0, ph1=2 * math.pi, n=72):
        return [P(tcen + bb * math.sin(ph0 + (ph1 - ph0) * k / n), scen + aa * math.cos(ph0 + (ph1 - ph0) * k / n))
                for k in range(n + 1)]

    layer = Image.new("RGBA", (ow * ss, oh * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    outer = ell(tc, sc, a, b)
    d.polygon(outer, fill=MOUTH_INSIDE)
    d.polygon(ell(tc + b * 0.30, sc, a * 0.70, b * 0.55, 0, math.pi), fill=MOUTH_TONGUE)
    lower_out = ell(tc, sc, a, b, 0.0, math.pi)
    lower_in = ell(tc - b * 0.05, sc, a * 0.86, b * 0.62, 0.0, math.pi)
    d.polygon(lower_out + lower_in[::-1], fill=beak_col)
    d.line(lower_in, fill=BEAK_OUTLINE, width=max(1, int(lw * 0.7 * ss)))
    d.line(outer, fill=BEAK_OUTLINE, width=int(lw * ss), joint="curve")
    layer = layer.resize((ow, oh), Image.LANCZOS)

    out = im.copy()
    out.alpha_composite(layer, (x0, y0))
    # 원래 윗부리(윤곽선 포함)를 다시 맨 위에
    grown = ndimage.binary_dilation(mask, iterations=max(2, int(round(lw * 0.9))))
    arr = np.asarray(im).copy()
    alpha = np.zeros((H, W), np.uint8)
    alpha[grown] = 255
    alpha = np.asarray(Image.fromarray(alpha).filter(ImageFilter.GaussianBlur(0.7)))
    arr[..., 3] = np.minimum(arr[..., 3], alpha)
    out.alpha_composite(Image.fromarray(arr, "RGBA"))
    return out


def prepare_characters(poses: set[str], work: Path, keep_bg: bool, max_h: int = 1000,
                       lipsync: bool = True) -> dict[str, tuple[Path, Path | None]]:
    """포즈별 (닫힌 입 PNG, 벌린 입 PNG) — 흰 배경 제거 → 부리 탐지 → _open 생성 → 같은 영역으로 자르기"""
    from PIL import Image

    out_dir = work / "characters"
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, tuple[Path, Path | None]] = {}
    ov_stamp = BEAK_OVERRIDES.read_text(encoding="utf-8") if BEAK_OVERRIDES.exists() else ""
    for pose in sorted(poses):
        src = CHAR_DIR / f"{pose}.png"
        if not src.exists():
            warn(f"캐릭터 이미지 없음: {src} → default.png 사용")
            src = CHAR_DIR / "default.png"
        if not src.exists():
            fail(f"캐릭터 이미지가 없습니다: {CHAR_DIR}")
        dst = out_dir / f"{pose}.png"
        dst_open = out_dir / f"{pose}_open.png"
        stamp = (f"{src.stat().st_mtime_ns}-{src.stat().st_size}-{keep_bg}-{max_h}-{lipsync}-"
                 f"{hashlib.md5(ov_stamp.encode()).hexdigest()[:8]}-v3")
        stamp_file = out_dir / f"{pose}.stamp"
        if dst.exists() and stamp_file.exists() and stamp_file.read_text() == stamp:
            result[pose] = (dst, dst_open if dst_open.exists() else None)
            continue
        im = Image.open(src).convert("RGBA")
        src_size = im.size
        if im.height > max_h:
            im = im.resize((round(im.width * max_h / im.height), max_h), Image.LANCZOS)
        a_min, _ = im.getchannel("A").getextrema()
        if not keep_bg and a_min == 255:
            log(f"캐릭터 '{pose}': 배경이 불투명 → 흰 배경 자동 제거")
            im = remove_white_background(im)
        im_open = None
        if lipsync:
            try:
                found = detect_beak(im, pose, src_size)
            except ImportError as e:
                found = None
                warn(f"립싱크에 필요한 패키지가 없습니다({e.name}) → 입 모양 없이 진행 (pip install opencv-python-headless scipy)")
            if found:
                mask, theta = found
                ys, xs = mask.nonzero()
                log(f"캐릭터 '{pose}': 부리 탐지 ({int(xs.min())},{int(ys.min())})-({int(xs.max())},{int(ys.max())}), "
                    f"기울기 {math.degrees(theta):+.1f}° → 입 벌린 이미지 생성")
                im_open = make_open_beak(im, mask, theta)
            else:
                warn(f"캐릭터 '{pose}': 부리를 찾지 못해 입 모양 없이 진행합니다. "
                     f"assets/character/beak_overrides.json 에 위치를 지정할 수 있어요.")
        bbox = im.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
        if bbox:
            im = im.crop(bbox)
            if im_open is not None:
                im_open = im_open.crop(bbox)
        im.save(dst, "PNG", compress_level=3)
        if im_open is not None:
            im_open.save(dst_open, "PNG", compress_level=3)
        elif dst_open.exists():
            dst_open.unlink()
        stamp_file.write_text(stamp)
        result[pose] = (dst, dst_open if im_open is not None else None)
    return result


# ---------------------------------------------------------------------------
# 4) 로컬 HTTP 서버 (file:// 보안 차단 회피)
# ---------------------------------------------------------------------------
class _Handler(http.server.SimpleHTTPRequestHandler):
    work_dir: Path = ROOT

    def log_message(self, *args):  # 조용히
        pass

    def translate_path(self, path: str) -> str:
        p = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
        if p.startswith("/__work__/"):
            rel = p[len("/__work__/"):]
            target = (self.work_dir / rel).resolve()
            if self.work_dir.resolve() in target.parents or target == self.work_dir.resolve():
                return str(target)
            return str(self.work_dir / "__forbidden__")
        return super().translate_path(path)


def start_server(work: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    handler = functools.partial(_Handler, directory=str(ROOT))
    _Handler.work_dir = work
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ---------------------------------------------------------------------------
# 5) Playwright 프레임 캡처 → FFmpeg 씬 클립
# ---------------------------------------------------------------------------
def scene_payload(j: SceneJob, prev_scene: dict | None, char_urls: dict[str, str], open_urls: dict[str, str],
                  total: int) -> dict:
    s = {k: v for k, v in j.scene.items() if not k.startswith("__")}
    s["duration"] = j.duration
    s["badge_times"] = j.badge_times
    s["character_src"] = char_urls.get(s.get("character_pose", "default"))
    s["character_open_src"] = open_urls.get(s.get("character_pose", "default"))
    s["scene_index"] = j.index
    s["scene_total"] = total
    s["badge_color_offset"] = 0
    s["mouth"] = "".join(str(x) for x in j.mouth)
    s["fps"] = j.frames / j.duration if j.duration else 30
    if prev_scene is not None:
        ps = prev_scene
        s.setdefault("prev_bg_color", ps.get("bg_color"))
        s.setdefault("prev_character_side", ps.get("character_side", "left"))
        s.setdefault("prev_character_pose", ps.get("character_pose", "default"))
        s.setdefault("prev_character_src", char_urls.get(ps.get("character_pose", "default")))
        if "character_flip" in ps:
            s.setdefault("prev_character_flip", ps["character_flip"])
    return s


def clip_signature(payload: dict, frames: int, fps: int, fmt: str, quality: int, crf: int) -> str:
    h = hashlib.sha256()
    h.update(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode())
    h.update(TEMPLATE.read_bytes())
    h.update(f"{frames}|{fps}|{fmt}|{quality}|{crf}".encode())
    return h.hexdigest()


async def render_clip(browser, base_url: str, payload: dict, j: SceneJob, out: Path, fps: int,
                      fmt: str, quality: int, crf: int, preset: str) -> None:
    page = await browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
    page.on("console", lambda m: m.type in ("error", "warning") and log(f"  [scene #{j.index + 1} console.{m.type}] {m.text}"))
    page.on("pageerror", lambda e: log(f"  [scene #{j.index + 1} pageerror] {e}"))
    await page.goto(f"{base_url}/templates/scene.html", wait_until="load")
    info = await page.evaluate("s => window.setupScene(s)", payload)
    if not info or not info.get("ok"):
        fail(f"scene #{j.index + 1}: setupScene 실패")

    tmp = out.with_suffix(".part.mp4")
    codec_in = "mjpeg" if fmt == "jpeg" else "png"
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "image2pipe", "-framerate", str(fps), "-c:v", codec_in, "-i", "-",
        "-frames:v", str(j.frames),
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-tune", "animation",
        "-pix_fmt", "yuv420p", "-r", str(fps), "-g", str(fps * 2),
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-movflags", "+faststart", "-an", str(tmp),
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    shot_kwargs: dict[str, Any] = {"type": fmt, "full_page": False, "caret": "hide"}
    if fmt == "jpeg":
        shot_kwargs["quality"] = quality
    t0 = time.time()
    last_log = t0
    try:
        for f in range(j.frames):
            t = f / fps
            await page.evaluate("([t, d]) => window.renderAtTime(t, d)", [t, j.duration])
            buf = await page.screenshot(**shot_kwargs)
            proc.stdin.write(buf)
            await proc.stdin.drain()
            now = time.time()
            if now - last_log > 15:
                log(f"  scene #{j.index + 1}: {f + 1}/{j.frames} frames ({(f + 1) / (now - t0):.1f} fps)")
                last_log = now
        proc.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass
    err = (await proc.stderr.read()).decode(errors="ignore")
    rc = await proc.wait()
    await page.close()
    if rc != 0:
        print(err[-3000:], file=sys.stderr)
        fail(f"scene #{j.index + 1}: FFmpeg 클립 인코딩 실패")
    tmp.replace(out)
    log(f"scene #{j.index + 1}: 클립 완료 {j.frames} frames / {j.duration:.2f}s ({time.time() - t0:.0f}s 소요)")


async def render_all(jobs: list[SceneJob], scenes: list[dict], char_files: dict[str, tuple[Path, Path | None]],
                     work: Path, args) -> None:
    from playwright.async_api import async_playwright

    clips_dir = work / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    srv, base = start_server(work)
    char_urls = {pose: f"/__work__/{p[0].relative_to(work).as_posix()}" for pose, p in char_files.items()}
    open_urls = {pose: f"/__work__/{p[1].relative_to(work).as_posix()}" for pose, p in char_files.items() if p[1]}
    try:
        async with async_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "args": ["--force-color-profile=srgb", "--font-render-hinting=none", "--hide-scrollbars",
                         "--disable-dev-shm-usage", "--no-sandbox"],
            }
            if os.environ.get("CHROMIUM_PATH"):
                launch_kwargs["executable_path"] = os.environ["CHROMIUM_PATH"]
            browser = await pw.chromium.launch(**launch_kwargs)
            sem = asyncio.Semaphore(max(1, args.workers))

            async def one(j: SceneJob):
                prev = scenes[j.index - 1] if j.index > 0 else None
                payload = scene_payload(j, prev, char_urls, open_urls, len(scenes))
                out = clips_dir / f"s{j.index + 1:03d}.mp4"
                sig = clip_signature(payload, j.frames, args.fps, args.frame_format, args.jpeg_quality, args.crf)
                sig_file = out.with_suffix(".sig")
                j.clip = out
                if out.exists() and sig_file.exists() and sig_file.read_text() == sig:
                    log(f"scene #{j.index + 1}: 변경 없음 → 기존 클립 재사용")
                    return
                async with sem:
                    log(f"scene #{j.index + 1}: 렌더링 시작 ({j.frames} frames)")
                    await render_clip(browser, base, payload, j, out, args.fps, args.frame_format,
                                      args.jpeg_quality, args.crf, args.preset)
                sig_file.write_text(sig)

            await asyncio.gather(*(one(j) for j in jobs))
            await browser.close()
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# 6) 합치기 + 배경음악 믹싱
# ---------------------------------------------------------------------------
def concat_narration(jobs: list[SceneJob], out: Path) -> None:
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        for j in jobs:
            with wave.open(str(j.audio_wav), "rb") as r:
                w.writeframes(r.readframes(r.getnframes()))


def concat_video(jobs: list[SceneJob], work: Path, out: Path) -> None:
    lst = work / "clips" / "concat.txt"
    lst.write_text("".join(f"file '{j.clip.resolve().as_posix()}'\n" for j in jobs), encoding="utf-8")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)])


def mix_final(video: Path, narration: Path, bgm: Path | None, out: Path, total: float, volume: float) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(narration)]
    if bgm and bgm.exists():
        fade_out_st = max(0.0, total - 3.0)
        cmd += ["-stream_loop", "-1", "-i", str(bgm)]
        fc = (
            f"[2:a]aresample={SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={volume},afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out_st:.3f}:d=3,"
            f"atrim=0:{total:.3f}[bgm];"
            f"[1:a]aformat=sample_fmts=fltp:channel_layouts=stereo[voice];"
            f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95:level=disabled[aout]"
        )
        cmd += ["-filter_complex", fc, "-map", "0:v:0", "-map", "[aout]"]
    else:
        warn(f"배경음악 파일이 없어 나레이션만 사용합니다: {bgm}")
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", str(SAMPLE_RATE),
            "-t", f"{total:.3f}", "-movflags", "+faststart", str(out)]
    run(cmd)


def probe_duration(path: Path) -> float:
    res = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def parse_only(spec: str | None, n: int) -> list[int]:
    if not spec:
        return list(range(n))
    picked: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            picked.update(range(int(a) - 1, int(b)))
        elif part:
            picked.add(int(part) - 1)
    return sorted(i for i in picked if 0 <= i < n)


def build_episode(scenes_path: Path, args) -> Path:
    t_start = time.time()
    doc, scenes = load_scenes(scenes_path)
    ep_name = scenes_path.parent.name
    work = (Path(args.out_dir).resolve() / ep_name)
    work.mkdir(parents=True, exist_ok=True)
    log(f"=== {scenes_path.relative_to(ROOT) if ROOT in scenes_path.parents else scenes_path} : 씬 {len(scenes)}개 ===")

    errors = validate_scenes(scenes)
    if errors:
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        fail(f"scenes.json 형식 오류 {len(errors)}건")
    issues = check_consistency(scenes)
    for msg in issues:
        warn(f"[일치 검사] {msg}")
    if issues and args.strict:
        fail(f"나레이션 ↔ 화면 불일치 {len(issues)}건 (--strict)")
    if not issues:
        log("일치 검사 통과: 배지·차트 수치가 모두 나레이션에 있습니다.")

    # 이전/다음 나레이션(TTS 문맥용)을 원본 순서 기준으로 기록
    for i, s in enumerate(scenes):
        s["__prev_narration__"] = str(scenes[i - 1].get("narration", "")).strip() if i > 0 else ""
        s["__next_narration__"] = str(scenes[i + 1].get("narration", "")).strip() if i + 1 < len(scenes) else ""

    picked = parse_only(args.only, len(scenes))
    if not picked:
        fail("--only 범위에 해당하는 씬이 없습니다.")
    jobs = [SceneJob(index=i, scene=scenes[i], narration=str(scenes[i]["narration"]).strip()) for i in picked]

    # 2) 음성
    prepare_audio(jobs, doc, work, Path(args.tts_cache).resolve(), use_tts=not args.no_tts)

    # 씬 길이(프레임 단위로 정확히) / 시작 시각 / 배지 시각
    cursor = 0.0
    for j in jobs:
        lead = float(j.scene.get("lead_in", args.lead_in))
        tail = float(j.scene.get("tail", args.tail))
        j.frames = max(int(math.ceil((lead + j.speech_sec + tail) * args.fps - 1e-6)), args.fps)
        j.duration = j.frames / args.fps
        j.start = cursor
        cursor += j.duration
        j.scene["lead_in"] = lead
        j.badge_times = compute_badge_times(j, lead)
        finalize_scene_audio(j, work, lead, args.fps)
        j.mouth = mouth_track(j, lead, args.fps)
    total = cursor
    log(f"총 길이 {total:.2f}초 ({int(total // 60)}분 {total % 60:.1f}초), 총 {sum(j.frames for j in jobs)} frames")

    # 3) 캐릭터 (이전 씬 포즈도 준비: 포즈 교체 크로스페이드용. --only 로 일부만 렌더링해도 원본 앞 씬 기준)
    poses = {j.scene.get("character_pose", "default") for j in jobs}
    for j in jobs:
        if j.index > 0:
            poses.add(scenes[j.index - 1].get("character_pose", "default"))
    char_files = prepare_characters(poses, work, keep_bg=args.keep_char_bg, lipsync=not args.no_lipsync)

    # 4) 렌더링
    asyncio.run(render_all(jobs, scenes, char_files, work, args))

    # 5) 합치기
    narration_wav = work / "narration.wav"
    concat_narration(jobs, narration_wav)
    video_only = work / "video_only.mp4"
    concat_video(jobs, work, video_only)
    final = work / args.output_name
    bgm = Path(args.bgm).resolve() if args.bgm else None
    mix_final(video_only, narration_wav, bgm, final, total, args.bgm_volume)

    # 6) 부가 산출물
    (work / "subtitles.srt").write_text(build_srt(jobs), encoding="utf-8")
    chapters = build_chapters(jobs)
    if chapters:
        (work / "chapters.txt").write_text(chapters + "\n", encoding="utf-8")
    timeline = [{
        "scene": j.index + 1, "start": round(j.start, 3), "duration": round(j.duration, 3),
        "speech_sec": round(j.speech_sec, 3), "frames": j.frames, "badge_times": j.badge_times,
        "visual_type": j.scene.get("visual_type"), "character_pose": j.scene.get("character_pose"),
        "mouth_open_ratio": round(sum(j.mouth) / max(len(j.mouth), 1), 3),
    } for j in jobs]
    (work / "timeline.json").write_text(json.dumps({"total_sec": round(total, 3), "scenes": timeline}, ensure_ascii=False, indent=2), encoding="utf-8")

    real = probe_duration(final)
    log(f"완료: {final} ({real:.2f}초, 예상 {total:.2f}초) — 소요 {time.time() - t_start:.0f}초")
    if abs(real - total) > 0.5:
        warn(f"최종 길이 차이 {real - total:+.2f}초")
    if IN_GHA and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fsum:
            fsum.write(f"### 🎬 {ep_name}\n\n- 씬 {len(jobs)}개, 길이 {int(real // 60)}분 {real % 60:.1f}초\n"
                       f"- 일치 검사 경고 {len(issues)}건\n- TTS: {'무음(테스트)' if args.no_tts or not os.environ.get('ELEVENLABS_API_KEY') else 'ElevenLabs'}\n\n")
            if chapters:
                fsum.write("```\n" + chapters + "\n```\n\n")
    return final


def build_srt(jobs: list[SceneJob]) -> str:
    out_lines: list[str] = []
    k = 0
    for j in jobs:
        lead = float(j.scene.get("lead_in", 0.0))
        text, starts, ends = compact_alignment(j.alignment or {})
        cursor = 0
        for sent in split_sentences(j.narration):
            sc = compact(sent)
            pos = text.find(sc, cursor) if sc else -1
            if pos < 0:
                continue
            a = j.start + lead + starts[pos]
            b = j.start + lead + ends[min(pos + len(sc) - 1, len(ends) - 1)]
            cursor = pos + len(sc)
            k += 1
            out_lines += [str(k), f"{srt_time(a)} --> {srt_time(max(b, a + 0.6))}", sent, ""]
    return "\n".join(out_lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="scenes.json → final_video.mp4")
    ap.add_argument("scenes", nargs="+", help="scenes.json 경로(또는 에피소드 폴더). 여러 개 가능")
    ap.add_argument("--out-dir", default=str(ROOT / "build"), help="작업/출력 폴더 (기본: build/<에피소드명>/)")
    ap.add_argument("--output-name", default="final_video.mp4")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--workers", type=int, default=max(1, min(4, (os.cpu_count() or 2) - 1)), help="동시에 렌더링할 씬 수")
    ap.add_argument("--no-tts", action="store_true", help="ElevenLabs 호출 없이 무음(추정 길이)으로 렌더링")
    ap.add_argument("--strict", action="store_true", help="나레이션↔화면 불일치가 있으면 실패 처리")
    ap.add_argument("--only", help="일부 씬만 렌더링 (예: 1-3,7)")
    ap.add_argument("--frame-format", choices=["jpeg", "png"], default="jpeg", help="캡처 이미지 포맷 (jpeg 가 2~3배 빠름)")
    ap.add_argument("--jpeg-quality", type=int, default=94)
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="veryfast")
    ap.add_argument("--lead-in", type=float, default=0.35, help="씬 시작 후 음성이 나오기까지 여백(초)")
    ap.add_argument("--tail", type=float, default=0.65, help="음성이 끝난 뒤 씬 여백(초)")
    ap.add_argument("--bgm", default=str(DEFAULT_BGM))
    ap.add_argument("--bgm-volume", type=float, default=0.08)
    ap.add_argument("--tts-cache", default=str(ROOT / ".tts_cache"))
    ap.add_argument("--keep-char-bg", action="store_true", help="캐릭터 PNG 흰 배경 자동 제거를 끔")
    ap.add_argument("--no-lipsync", action="store_true", help="부리 립싱크(입 벌린 이미지 생성)를 끔")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            fail(f"{tool} 가 설치되어 있지 않습니다.")
    if not TEMPLATE.exists():
        fail(f"템플릿이 없습니다: {TEMPLATE}")

    outputs = [build_episode(resolve_scenes_path(p), args) for p in args.scenes]
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"video={outputs[0]}\n")
            f.write(f"work_dir={outputs[0].parent}\n")
    for o in outputs:
        log(f"🎬 {o}")


if __name__ == "__main__":
    main()
