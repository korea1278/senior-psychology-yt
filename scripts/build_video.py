#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scenes.json → 1080p/30fps MP4 자동 렌더링 파이프라인

  1) scenes.json 검증 + 나레이션/배지/차트 수치 일치 검사
  2) 각 씬 narration → ElevenLabs TTS (eleven_multilingual_v2, mp3_44100_128, 글자 단위 타임스탬프 포함)
     · 음성 길이를 PCM 샘플 수로 정확히 측정
     · 같은 문장은 .tts_cache/ 에 캐시해서 재실행 시 크레딧을 다시 쓰지 않음
  3) 립싱크: 음성 파형(RMS) + 음절 타임스탬프 + 모음 모양으로 프레임별 입 벌림(mouth_open 0~1) 계산,
     인접 3프레임 이동평균으로 부드럽게 → templates/scene.html 의 SVG 벡터 부엉이가 부리를 3단계로 여닫음
  4) Playwright(Chromium)로 templates/scene.html 을 로컬 HTTP 서버로 띄워
     window.renderAtTime(t, d, mouthOpen) 을 30fps 로 호출하며
     프레임을 캡처 → FFmpeg 로 씬별 클립(mp4) 생성 (여러 씬 병렬 렌더링)
  5) 씬 클립 이어붙이기 + 나레이션 트랙 + 배경음악(볼륨 0.08, 무한 루프) 믹싱 → final_video.mp4
  6) 덤: subtitles.srt (자막), chapters.txt (유튜브 챕터), timeline.json,
     youtube_meta.txt (scenes.json 의 "youtube" 또는 youtube.json 이 있을 때: 제목·설명·태그·카테고리)
  +) 썸네일: scenes.json 최상단 "thumbnail" 객체 → templates/thumbnail.html (1280x720) → thumbnail.png

사용 예:
  python scripts/build_video.py episodes/ep01/scenes.json
  python scripts/build_video.py episodes/ep01               # 폴더를 줘도 됨
  python scripts/build_video.py episodes/ep01/scenes.json --no-tts --only 1-3   # API 호출 없이 무음 테스트
  python scripts/build_video.py episodes/ep01 --thumbnail-only                  # 썸네일만 빠르게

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
import mimetypes
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "scene.html"
OWL_RIG = ROOT / "templates" / "owl_rig.js"
THUMB_TEMPLATE = ROOT / "templates" / "thumbnail.html"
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

# 썸네일 ("thumbnail" 객체, scenes.json 최상단)
THUMB_FIELDS = ["top_highlight", "line2_white", "line3_white", "bottom_badge", "bottom_red", "icon_type", "owl_pose"]
THUMB_TEXT_FIELDS = THUMB_FIELDS[:5]
THUMB_POSES = POSES + ["shock", "point_side", "finger_up"]   # 썸네일 전용 표정·손동작 포함
THUMB_ICONS = ["teacup", "hourglass", "heart", "brain", "clock", "letter"]
THUMB_ARTS = ["couple_apart", "couple_happy", "phone_wait", "friends_weekly", "inlaw_door", "tone_bubble"]          # templates/thumbnail.html 의 ART 그림
THUMB_ROW_STYLES = ["yellow", "white", "green", "box", "red", "badge_red"]
THUMB_QUOTES = "'‘’"   # 강조용 작은따옴표만 허용 ('이것', '이때'). ? ~ ! 등은 금지
THUMB_MIDDOT = "·"       # 가운뎃점은 4행 출처 배지(bottom_badge)에서 기관을 묶을 때만 허용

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
    mouth: list[float] = field(default_factory=list)  # 프레임별 입 벌림 정도 0.0(다뭄) ~ 1.0(활짝)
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
        # 소수점(10.3%)은 숫자의 일부이므로 남기고, 나머지 마침표·기호만 지운다
        tok = re.sub(r"[\"'“”‘’()\[\]{}<>!?:;~·…%]|(?<!\d)\.|\.(?!\d)", "", tok)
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
# 2-a) 립싱크: 음성 파형(RMS) + 음절 타임스탬프 + 모음 모양 → 프레임별 입 벌림 정도(0~1)
# ---------------------------------------------------------------------------
HANGUL_RE = re.compile(r"[가-힣A-Za-z0-9]")
# 한글 중성(모음) 순서: ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ → 입이 벌어지는 정도
VOWEL_OPEN = [1.0, 0.95, 1.0, 0.95, 0.85, 0.8, 0.85, 0.8, 0.65, 1.0, 0.95, 0.7, 0.65,
              0.55, 0.85, 0.8, 0.6, 0.55, 0.45, 0.5, 0.45]


def vowel_openness(ch: str) -> float:
    code = ord(ch) - 0xAC00
    if 0 <= code < 11172:
        return VOWEL_OPEN[(code // 28) % 21]
    return 0.8 if ch.isalnum() else 0.0


def syllables(j: SceneJob, lead: float, fps: int) -> list[tuple[int, float]]:
    """(음절 시작 프레임, 모음 벌림 정도) — 한글 한 글자 = 한 음절, ElevenLabs 글자 타임스탬프 기준"""
    text, starts, _ = compact_alignment(j.alignment or {})
    out = []
    for k, ch in enumerate(text):
        if HANGUL_RE.match(ch):
            out.append((int(round((lead + starts[k]) * fps)), vowel_openness(ch)))
    return sorted(out)


def mouth_track(j: SceneJob, lead: float, fps: int) -> list[float]:
    """
    프레임별 입 벌림 정도(0.0 ~ 1.0). scene.html 이 3단계로 그림:
      < 0.15 다문 부리 / 0.15 ~ 0.55 반쯤 벌림 / >= 0.55 활짝 벌림
    1) 프레임(1/fps 초)마다 음성 RMS → dB → 이 씬의 잡음 바닥~상위 95% 로 0~1 정규화 (묵음 = 0)
    2) 음절(한글 한 글자)마다 앞 55% 는 모음 모양만큼 벌리고, 뒤 45% 는 다물어 발음 리듬을 만듦
    3) 인접 3프레임 이동평균으로 파르르 떨림 제거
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
        floor = max(float(np.percentile(arr, 10)), hi - 36.0)
        rng = max(hi - floor, 6.0)
        level = [min(1.0, max(0.0, (d - floor) / rng)) for d in dbs]
        level = [0.0 if v < 0.12 else v ** 0.8 for v in level]
    else:
        text, starts, ends = compact_alignment(j.alignment or {})
        for k, ch in enumerate(text):
            if not HANGUL_RE.match(ch):
                continue
            f0 = int((lead + starts[k]) * fps)
            f1 = max(f0 + 1, int((lead + ends[k]) * fps))
            for f in range(max(0, f0), min(n, f1 + 1)):
                level[f] = 0.9

    # 음절 리듬 × 모음 모양
    syl = syllables(j, lead, fps)
    shape = [None] * n
    for k, (st, op) in enumerate(syl):
        en = syl[k + 1][0] if k + 1 < len(syl) else st + 5
        span = max(min(en - st, 9), 2)                 # 쉼표 뒤 긴 쉼은 최대 0.3초까지만 한 음절로
        for f in range(max(0, st), min(n, st + span)):
            ph = (f - st) / span
            shape[f] = op if ph < 0.55 else op * 0.08
    raw = []
    for f in range(n):
        v = level[f]
        if shape[f] is not None:
            v *= shape[f]
        raw.append(v)
    # 인접 3프레임 이동평균
    out = []
    for f in range(n):
        win = raw[max(0, f - 1):f + 2]
        out.append(round(sum(win) / len(win), 3))
    return out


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


YT_TAGS_MAX = 500  # 유튜브 태그 칸 글자 수 한도


def load_youtube(doc: dict, scenes_path: Path) -> dict | None:
    """유튜브 업로드 정보: scenes.json 의 "youtube" 객체, 없으면 같은 폴더의 youtube.json.
    youtube.json 은 push 해도 렌더링이 다시 돌지 않으므로, 영상이 나온 뒤에 고칠 때 편합니다."""
    yt = doc.get("youtube")
    side = scenes_path.parent / "youtube.json"
    if not yt and side.exists():
        try:
            yt = json.loads(side.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            warn(f"{side} JSON 문법 오류 → 유튜브 정보 생략: {e}")
            return None
    return yt if isinstance(yt, dict) else None


def chapter_marks(scenes: list[dict], starts: list[float]) -> list[tuple[float, str]]:
    out, last = [], None
    for s, t in zip(scenes, starts):
        ch = s.get("chapter") or ""
        if ch and ch != last:
            out.append((t, ch))
            last = ch
    return out


def build_youtube_meta(yt: dict, marks: list[tuple[float, str]], total: float) -> str:
    """제목 후보·설명(챕터 자동 삽입)·해시태그·태그·카테고리를 붙여넣기 좋은 텍스트로."""
    names = yt.get("chapter_titles") or {}
    lines = []
    for i, (t, ch) in enumerate(marks):
        t = 0.0 if i == 0 else t
        m, sec = divmod(int(t), 60)
        lines.append(f"{m:02d}:{sec:02d} {names.get(ch, ch)}")
    chapters = "\n".join(lines)
    desc = str(yt.get("description", "")).strip()
    desc = desc.replace("{chapters}", chapters) if "{chapters}" in desc else (desc + "\n\n" + chapters).strip()
    tags_h = [h if h.startswith("#") else "#" + h for h in yt.get("hashtags", [])]
    if tags_h:
        desc += "\n\n" + " ".join(tags_h)
    tags = ", ".join(yt.get("tags", []))
    if len(tags) > YT_TAGS_MAX:
        warn(f"유튜브 태그가 {len(tags)}자로 {YT_TAGS_MAX}자 한도를 넘습니다.")
    m, sec = divmod(int(round(total)), 60)
    out = ["[제목 후보] (100자 이내, 앞 40자 안에 핵심어)"]
    out += [f"{i}. {t}" for i, t in enumerate(yt.get("titles", []), 1)]
    out += ["", "[설명] 아래 내용을 그대로 붙여 넣으세요", desc, "",
            f"[태그] ({len(tags)}자 / {YT_TAGS_MAX}자)", tags, "",
            "[카테고리]", str(yt.get("category", "교육")), "",
            "[기타 설정]", f"- 영상 길이: {m}분 {sec}초",
            "- 동영상 언어·자막 언어: 한국어 (자막은 subtitles.srt 업로드)",
            "- 시청자층: 아동용 아님", "- 썸네일: thumbnail.png"]
    return "\n".join(out) + "\n"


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
def scene_payload(j: SceneJob, prev_scene: dict | None, total: int) -> dict:
    s = {k: v for k, v in j.scene.items() if not k.startswith("__")}
    s["duration"] = j.duration
    s["badge_times"] = j.badge_times
    s["scene_index"] = j.index
    s["scene_total"] = total
    s["badge_color_offset"] = 0
    s["mouth_open"] = j.mouth          # 미리보기/디버그용 (캡처 때는 renderAtTime 세 번째 인자로 직접 전달)
    s["fps"] = j.frames / j.duration if j.duration else 30
    if prev_scene is not None:
        ps = prev_scene
        s.setdefault("prev_bg_color", ps.get("bg_color"))
        s.setdefault("prev_character_side", ps.get("character_side", "left"))
        s.setdefault("prev_character_pose", ps.get("character_pose", "default"))
        if "character_flip" in ps:
            s.setdefault("prev_character_flip", ps["character_flip"])
    return s


def clip_signature(payload: dict, frames: int, fps: int, fmt: str, quality: int, crf: int) -> str:
    h = hashlib.sha256()
    h.update(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode())
    h.update(TEMPLATE.read_bytes())
    h.update(OWL_RIG.read_bytes())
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
            m = j.mouth[f] if f < len(j.mouth) else 0.0
            await page.evaluate("([t, d, m]) => window.renderAtTime(t, d, m)", [t, j.duration, m])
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


async def render_all(jobs: list[SceneJob], scenes: list[dict], work: Path, args) -> None:
    from playwright.async_api import async_playwright

    clips_dir = work / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    srv, base = start_server(work)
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
                payload = scene_payload(j, prev, len(scenes))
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


# ---------------------------------------------------------------------------
# 썸네일 (templates/thumbnail.html → thumbnail.png, 1280x720)
# ---------------------------------------------------------------------------
def thumb_texts(thumb: dict) -> list[tuple[str, str, bool]]:
    """(위치, 글자, 가운뎃점 허용) 목록. 새 형식(rows)과 예전 4단 형식 모두 지원."""
    rows = thumb.get("rows")
    if isinstance(rows, list) and rows:
        out = []
        for i, r in enumerate(rows):
            r = r if isinstance(r, dict) else {"text": str(r)}
            out.append((f"rows[{i}].text", str(r.get("text", "")), False))
            if r.get("badge"):
                out.append((f"rows[{i}].badge", str(r.get("badge", "")), True))
        return out
    return [(k, str(thumb.get(k, "")), k == "bottom_badge") for k in THUMB_TEXT_FIELDS]


def thumb_badges(thumb: dict) -> list[str]:
    rows = thumb.get("rows")
    if isinstance(rows, list) and rows:
        return [str(r.get("badge", "")) for r in rows if isinstance(r, dict) and r.get("badge")]
    return [str(thumb.get("bottom_badge", ""))]


def check_thumbnail(thumb: dict, scenes: list[dict]) -> list[str]:
    """썸네일 카피 규칙 검사. 렌더링은 막지 않고 경고만 냅니다."""
    issues: list[str] = []
    rows = thumb.get("rows")
    if isinstance(rows, list) and rows:
        if not 3 <= len(rows) <= 5:
            issues.append(f"thumbnail.rows 는 3~5줄이 좋습니다 (지금 {len(rows)}줄)")
        for i, r in enumerate(rows):
            st = (r or {}).get("style") if isinstance(r, dict) else None
            if st not in THUMB_ROW_STYLES:
                issues.append(f"thumbnail.rows[{i}].style '{st}' 는 없는 스타일 → white (가능: {', '.join(THUMB_ROW_STYLES)})")
        art = str(thumb.get("art", "")).strip()
        if not art:
            issues.append("thumbnail.art 가 비어 있습니다 (오른쪽 위 그림).")
        elif art not in THUMB_ARTS + THUMB_ICONS:
            issues.append(f"thumbnail.art '{art}' 는 없는 그림 → teacup (가능: {', '.join(THUMB_ARTS + THUMB_ICONS)})")
        if not str(thumb.get("owl_pose", "")).strip():
            issues.append("thumbnail.owl_pose 가 비어 있습니다.")
    else:
        for k in THUMB_FIELDS:
            if not str(thumb.get(k, "")).strip():
                issues.append(f"thumbnail.{k} 가 비어 있습니다.")
        icon = str(thumb.get("icon_type", "")).strip()
        if icon and icon not in THUMB_ICONS + THUMB_ARTS:
            issues.append(f"thumbnail.icon_type '{icon}' 는 없는 아이콘 → teacup (가능: {', '.join(THUMB_ICONS)})")
    pose = str(thumb.get("owl_pose", "")).strip()
    if pose and pose not in THUMB_POSES:
        issues.append(f"thumbnail.owl_pose '{pose}' 는 없는 포즈 → empathy (가능: {', '.join(THUMB_POSES)})")

    pairs = 0
    for where, text, middot_ok in thumb_texts(thumb):
        ok = THUMB_QUOTES + (THUMB_MIDDOT if middot_ok else "")
        bad = sorted({ch for ch in text if not (ch.isalnum() or ch.isspace() or ch in ok)})
        if bad:
            issues.append(f"thumbnail.{where}: 쓸 수 없는 기호 {' '.join(bad)} "
                          f"(강조용 작은따옴표 '...' 만 허용, 가운뎃점은 출처 배지에서만)")
        if re.search(r"\d{1,2}\s*:\s*\d{2}", text):
            issues.append(f"thumbnail.{where}: 재생 시간처럼 보이는 숫자('{text}')는 넣지 않습니다.")
        quotes = sum(text.count(q) for q in THUMB_QUOTES)
        if quotes % 2:
            issues.append(f"thumbnail.{where}: 작은따옴표 짝이 맞지 않습니다('{text}').")
        pairs += quotes // 2
    if pairs > 2:
        issues.append(f"thumbnail: 강조 따옴표가 {pairs}쌍입니다 (규칙: 한 썸네일당 1~2쌍, 핵심 단어에만)")

    # 배지에 적은 기관(예: 하버드·예일대, 코넬·버클리 연구가 밝힌)이 실제 나레이션에 나오는지 확인
    narr = compact(" ".join(str(s.get("narration", "")) for s in scenes))
    for badge in thumb_badges(thumb):
        for part in re.split(r"[·,/]", badge):
            words = part.split()
            if not words:
                continue
            name = re.sub(r"(대학교|대학|대|연구팀|연구|가|이|의)$", "", words[0]) if len(words[0]) > 2 else words[0]
            if name and name not in narr:
                issues.append(f"thumbnail 배지: '{words[0]}' 가 나레이션에 나오지 않습니다 (영상 내용과 다른 출처 표기)")
    return issues


def load_art_image(ref: Any, ep_dir: Path | None) -> str | None:
    """thumbnail.art_image (에피소드 폴더 안 파일 이름 또는 https URL) → data URL. 실패하면 경고 후 그림(art)으로 대체."""
    if not ref:
        return None
    ref = str(ref).strip()
    try:
        if ref.startswith("https://"):
            req = urllib.request.Request(ref, headers={"User-Agent": "Mozilla/5.0 (thumbnail builder)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data, ctype = r.read(), (r.headers.get_content_type() or "image/jpeg")
        else:
            path = (ep_dir / ref) if ep_dir else Path(ref)
            data = path.read_bytes()
            ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    except Exception as e:
        warn(f"[썸네일] art_image '{ref}' 를 읽지 못해 art 그림을 씁니다: {e}")
        return None
    return f"data:{ctype};base64," + base64.b64encode(data).decode("ascii")


async def _render_thumbnail(thumb: dict, work: Path, out: Path) -> dict:
    from playwright.async_api import async_playwright

    srv, base = start_server(work)
    try:
        async with async_playwright() as pw:
            kw: dict[str, Any] = {"args": ["--force-color-profile=srgb", "--font-render-hinting=none", "--no-sandbox"]}
            if os.environ.get("CHROMIUM_PATH"):
                kw["executable_path"] = os.environ["CHROMIUM_PATH"]
            browser = await pw.chromium.launch(**kw)
            page = await browser.new_page(viewport={"width": 1280, "height": 720}, device_scale_factor=1)
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.goto(f"{base}/templates/thumbnail.html", wait_until="load")
            await page.evaluate("document.fonts.ready.then(() => true)")
            info = await page.evaluate("d => window.setupThumbnail(d)", thumb)
            await page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            if thumb.get("_art_image_data"):
                await page.wait_for_timeout(500)   # 사진 디코딩 대기
            await page.locator("#thumb").screenshot(path=str(out), type="png")
            await browser.close()
            if errors:
                info = dict(info or {}, errors=errors)
            return info or {}
    finally:
        srv.shutdown()


def build_thumbnail(doc: dict, scenes: list[dict], work: Path, required: bool = False, ep_dir: Path | None = None) -> Path | None:
    thumb = doc.get("thumbnail")
    if not isinstance(thumb, dict) or not thumb:
        msg = "scenes.json 최상단에 \"thumbnail\" 객체가 없어 썸네일을 건너뜁니다."
        if required:
            fail(msg)
        warn(msg)
        return None
    for msg in check_thumbnail(thumb, scenes):
        warn(f"[썸네일 검사] {msg}")
    if not THUMB_TEMPLATE.exists():
        fail(f"썸네일 템플릿이 없습니다: {THUMB_TEMPLATE}")
    thumb = dict(thumb)
    img = load_art_image(thumb.get("art_image"), ep_dir)
    if img:
        thumb["_art_image_data"] = img
    out = work / "thumbnail.png"
    try:
        info = asyncio.run(_render_thumbnail(thumb, work, out))
    except Exception as e:  # 썸네일 실패가 영상 렌더링까지 막지 않도록
        if required:
            raise
        warn(f"썸네일 렌더링 실패: {e}")
        return None
    for w in info.get("warnings", []):
        warn(f"[썸네일] {w}")
    for e in info.get("errors", []):
        warn(f"[썸네일 pageerror] {e}")
    if info.get("overflow"):
        warn("[썸네일] 카피가 좌측 65% 영역을 넘칩니다. 줄을 더 짧게 써 주세요.")
    log(f"썸네일 완료: {out} (글자 크기 {info.get('sizes')})")
    return out


def build_episode(scenes_path: Path, args) -> Path | None:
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

    # 1-2) 썸네일 (TTS 없이 바로 만들 수 있으므로 먼저)
    #      episodes/<ep>/thumbnail.json 이 있으면 scenes.json 의 "thumbnail" 대신 사용 (영상 재렌더 없이 썸네일만 고치기)
    thumb_file = scenes_path.parent / "thumbnail.json"
    if thumb_file.exists():
        try:
            doc["thumbnail"] = json.loads(thumb_file.read_text(encoding="utf-8-sig"))
            log(f"썸네일 설정: {thumb_file.name} 사용")
        except json.JSONDecodeError as e:
            warn(f"{thumb_file} JSON 문법 오류 → scenes.json 의 thumbnail 사용: {e}")
    thumb_path = build_thumbnail(doc, scenes, work, required=args.thumbnail_only, ep_dir=scenes_path.parent)
    if args.thumbnail_only:
        return thumb_path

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

    # 4) 렌더링
    asyncio.run(render_all(jobs, scenes, work, args))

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
        "mouth_levels": {"closed": sum(1 for m in j.mouth if m < 0.15),
                         "half": sum(1 for m in j.mouth if 0.15 <= m < 0.55),
                         "wide": sum(1 for m in j.mouth if m >= 0.55)},
    } for j in jobs]
    (work / "timeline.json").write_text(json.dumps({"total_sec": round(total, 3), "scenes": timeline}, ensure_ascii=False, indent=2), encoding="utf-8")
    yt = load_youtube(doc, scenes_path)
    if yt:
        marks = chapter_marks([j.scene for j in jobs], [j.start for j in jobs])
        (work / "youtube_meta.txt").write_text(build_youtube_meta(yt, marks, total), encoding="utf-8")

    real = probe_duration(final)
    log(f"완료: {final} ({real:.2f}초, 예상 {total:.2f}초) — 소요 {time.time() - t_start:.0f}초")
    if abs(real - total) > 0.5:
        warn(f"최종 길이 차이 {real - total:+.2f}초")
    if IN_GHA and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fsum:
            fsum.write(f"### 🎬 {ep_name}\n\n- 씬 {len(jobs)}개, 길이 {int(real // 60)}분 {real % 60:.1f}초\n"
                       f"- 썸네일: {'thumbnail.png 생성' if thumb_path else '없음'}\n"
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
    ap.add_argument("--thumbnail-only", action="store_true", help="영상 없이 thumbnail.png 만 빠르게 생성 (TTS 호출 없음)")
    args = ap.parse_args()

    for tool in ([] if args.thumbnail_only else ["ffmpeg", "ffprobe"]):
        if not shutil.which(tool):
            fail(f"{tool} 가 설치되어 있지 않습니다.")
    if not TEMPLATE.exists():
        fail(f"템플릿이 없습니다: {TEMPLATE}")

    outputs = [build_episode(resolve_scenes_path(p), args) for p in args.scenes]
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out and not args.thumbnail_only:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"video={outputs[0]}\n")
            f.write(f"work_dir={outputs[0].parent}\n")
    for o in outputs:
        log(f"🎬 {o}")


if __name__ == "__main__":
    main()
