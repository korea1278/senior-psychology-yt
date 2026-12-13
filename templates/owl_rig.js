/* 부엉이 상담가 SVG 리그 — templates/scene.html(영상)과 templates/thumbnail.html(썸네일)이 함께 씁니다.
 * window.OwlRig = { buildOwl(svg, poseName), updateOwl(rig, t, mouthOpen), POSES, VIEWBOX }
 * 영상 쪽 모양·립싱크·깜빡임 코드는 scene.html 에 있던 것을 그대로 옮긴 것입니다. */
(function () {
  "use strict";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const TAU = Math.PI * 2;
  function el(tag, attrs, parent) {
    const e = document.createElementNS(SVG_NS, tag);
    if (attrs) for (const k in attrs) if (attrs[k] !== undefined && attrs[k] !== null) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }

  /* =====================================================================
   * 부엉이 상담가 — 2D 벡터(SVG) 캐릭터 리그
   *   · 몸통은 고정, 포즈별로 팔/손·고개 각도·눈썹·시선만 다르게 조립
   *   · 부리 3단계(다뭄 / 반쯤 / 활짝), 눈꺼풀 깜빡임
   *   좌표계: viewBox "-60 0 720 800", 캐릭터 중심 x=300, 몸통 아래 끝 y=800
   * ===================================================================== */
  const OWL_C = {
    line: "#4A3525", fur: "#B98352", furDark: "#94623A", face: "#F6E7CC", faceShade: "#E9CFA6",
    beak: "#F2AC42", beakDark: "#D98B25", mouth: "#7A2E28", tongue: "#E8857A",
    iris: "#F3B54E", irisRing: "#C8852A", pupil: "#2A1C12", blush: "#F29C8F",
    cardigan: "#E4C89F", cardiganDark: "#CFAD7C", shirt: "#FBF5E6", shirtShade: "#E9DFCB",
    hand: "#9C6A42", button: "#8A5B38", bulb: "#FFD45A", bulbGlow: "#FFE89A"
  };
  const OWL_LW = 6;
  const SL = [154, 508], SR = [446, 508];   // 어깨 (가디건 몸통 안쪽에서 시작해 자연스럽게 이어짐)
  const REST_L = [SL, [98, 650], [112, 822]];
  const REST_R = [SR, [502, 650], [488, 822]];

  // 포즈 정의: 오른쪽(카드 쪽) 팔/왼팔 [어깨, 팔꿈치 쪽 곡선 기준점, 손목], 손 모양·각도, 고개 기울기, 눈썹, 시선, 기본 눈꺼풀
  const OWL_POSES = {
    default:   { R: { pts: REST_R }, L: { pts: REST_L }, tilt: 0,  brow: [0, 0, 0, 0],      gaze: [0, 0],  lid: 0 },
    explain:   { R: { pts: [SR, [540, 664], [572, 596]], hand: "open", ang: 52 }, L: { pts: REST_L },
                 tilt: 3,  brow: [-5, -3, -5, -3],  gaze: [8, 0],  lid: 0 },
    point_one: { R: { pts: [SR, [584, 612], [556, 440]], hand: "point", ang: -6 }, L: { pts: REST_L },
                 tilt: -2, brow: [-7, -2, -7, -2],  gaze: [5, -5], lid: 0 },
    think:     { R: { pts: [SR, [470, 720], [356, 552]], hand: "fist", ang: -24 }, L: { pts: REST_L },
                 tilt: -6, brow: [2, 2, -12, -8],   gaze: [7, -10], lid: 0.12 },
    empathy:   { R: { pts: [SR, [486, 720], [372, 640]], hand: "open", ang: -64 }, L: { pts: REST_L },
                 tilt: -7, brow: [-13, 6, -13, 6],  gaze: [0, 4],  lid: 0.28 },
    warning:   { R: { pts: [SR, [600, 660], [590, 474]], hand: "open", ang: 4 }, L: { pts: REST_L },
                 tilt: 0,  brow: [12, -6, 12, -6],  gaze: [0, 0],  lid: 0.16 },
    idea:      { R: { pts: [SR, [604, 560], [568, 372]], hand: "point", ang: 2 }, L: { pts: REST_L },
                 tilt: -3, brow: [-12, -12, -12, -12], gaze: [3, -8], lid: 0, bulb: true },
    greet:     { R: { pts: [SR, [610, 620], [598, 452]], hand: "open", ang: 10, wave: true }, L: { pts: REST_L },
                 tilt: 2,  brow: [-8, -6, -8, -6],  gaze: [0, 0],  lid: 0 },
    // ---- 썸네일 전용 표정·손동작 (참고 썸네일의 캐릭터 연기) ----
    // shock: 두 손으로 입(부리)을 가리고 눈을 크게 뜬 놀람 (참고 1·4번)
    shock:      { R: { pts: [SR, [560, 560], [362, 438]], hand: "open", ang: -30 },
                  L: { pts: [SL, [40, 560], [238, 438]], hand: "open", ang: 30 },
                  tilt: 0, brow: [10, -12, 10, -12], gaze: [0, -2], lid: 0, pupil: 0.72, mouth: 0 },
    // point_side: 팔을 옆으로 쭉 뻗어 글자를 가리키며 소리치는 얼굴 (참고 2번). 썸네일에서는 좌우 반전되어 왼쪽(글자)을 가리킴
    point_side: { R: { pts: [SR, [560, 520], [650, 488]], hand: "point", ang: 90 }, L: { pts: REST_L },
                  tilt: 3, brow: [12, -6, 12, -6], gaze: [10, 0], lid: 0, pupil: 0.8, mouth: 2 },
    // finger_up: 검지를 세우고 자신 있게 웃는 얼굴 (참고 3번)
    finger_up:  { R: { pts: [SR, [590, 600], [566, 452]], hand: "point", ang: -4 }, L: { pts: REST_L },
                  tilt: -3, brow: [9, -5, 9, -5], gaze: [-4, -2], lid: 0.1, mouth: 1 }
  };

  function owlPath(parent, d, fill, stroke, sw, extra) {
    return el("path", Object.assign({ d, fill: fill || "none", stroke: stroke || "none", "stroke-width": sw || 0,
      "stroke-linejoin": "round", "stroke-linecap": "round" }, extra || {}), parent);
  }

  // 둥근 날개 손 (손목 = 원점, 손끝 = -y 방향). 엄지는 +x 쪽
  function owlHand(parent, type) {
    const g = el("g", {}, parent);
    const C = OWL_C, lw = 5;
    const grain = "#7A4E30";
    if (type === "point") {
      // 말아 쥔 손 + 통통하고 둥근 검지 하나
      owlPath(g, "M -26 -2 C -34 -20 -32 -46 -16 -54 C -10 -57 -5 -56 -2 -53 " +
                 "C -5 -74 -4 -96 8 -99 C 20 -101 22 -78 18 -54 " +
                 "C 28 -52 34 -40 32 -28 C 42 -30 50 -20 44 -10 C 38 0 20 10 4 10 C -10 10 -22 6 -26 -2 Z",
        C.hand, C.line, lw);
      owlPath(g, "M -20 -40 C -12 -36 -6 -37 -2 -42 M -22 -26 C -14 -21 -6 -22 0 -27 M 8 -72 C 10 -66 10 -62 8 -58",
        "none", grain, 3);
    } else if (type === "fist") {
      owlPath(g, "M -26 -2 C -34 -24 -28 -58 0 -60 C 28 -62 36 -30 30 -14 C 40 -18 48 -8 42 0 " +
                 "C 34 10 14 12 0 12 C -14 12 -22 6 -26 -2 Z", C.hand, C.line, lw);
      owlPath(g, "M -12 -56 C -8 -48 -8 -42 -12 -36 M 4 -58 C 8 -50 8 -44 4 -38 M 18 -52 C 21 -46 21 -42 18 -37",
        "none", grain, 3);
    } else {
      // 펼친 손: 하나로 둥글게 이어진 손바닥 실루엣 + 부드러운 엄지
      owlPath(g, "M -24 -2 C -34 -22 -36 -56 -26 -74 C -18 -90 14 -92 24 -76 " +
                 "C 30 -64 30 -40 27 -26 C 36 -34 48 -38 54 -30 C 60 -22 50 -6 36 4 " +
                 "C 22 12 -16 12 -24 -2 Z", C.hand, C.line, lw);
      owlPath(g, "M -12 -80 C -13 -72 -13 -66 -11 -60 M 2 -84 C 1 -76 1 -70 3 -63 M 15 -79 C 14 -72 14 -67 16 -61",
        "none", grain, 3);
    }
    return g;
  }

  function owlArm(parent, spec) {
    const C = OWL_C;
    const [S, E, Wr] = spec.pts;
    // 어깨 → 손목을 잇는 부드러운 곡선 (E 를 조절점으로 하는 2차 곡선을 3차 베지어로)
    const P1 = [S[0] + (E[0] - S[0]) * 2 / 3, S[1] + (E[1] - S[1]) * 2 / 3];
    const P2 = [Wr[0] + (E[0] - Wr[0]) * 2 / 3, Wr[1] + (E[1] - Wr[1]) * 2 / 3];
    const bez = (t) => {
      const u = 1 - t;
      return [u * u * u * S[0] + 3 * u * u * t * P1[0] + 3 * u * t * t * P2[0] + t * t * t * Wr[0],
              u * u * u * S[1] + 3 * u * u * t * P1[1] + 3 * u * t * t * P2[1] + t * t * t * Wr[1]];
    };
    // 손목 쪽 진행 방향
    const pre = bez(0.97);
    let ex = Wr[0] - pre[0], ey = Wr[1] - pre[1];
    const el_ = Math.hypot(ex, ey) || 1;
    const dirEnd = [ex / el_, ey / el_];
    const g = el("g", {}, parent);
    // 소매: 어깨→손목 3차 베지어 곡선(C)을 두껍게 — 진한 갈색 윤곽 위에 가디건 색을 덧그려 통통한 소매
    const dC = `M ${S[0]} ${S[1]} C ${P1[0].toFixed(1)} ${P1[1].toFixed(1)} ${P2[0].toFixed(1)} ${P2[1].toFixed(1)} ${Wr[0]} ${Wr[1]}`;
    owlPath(g, dC, "none", C.line, 64 + OWL_LW * 2);
    owlPath(g, dC, "none", C.cardigan, 64);
    // 어깨 쪽은 몸통과 하나로 이어지도록 윤곽 없이 덮기
    const s1 = bez(0.08);
    el("circle", { cx: S[0], cy: S[1], r: 36, fill: C.cardigan }, g);
    el("circle", { cx: s1[0], cy: s1[1], r: 32, fill: C.cardigan }, g);
    // 소매 안쪽 부드러운 니트 결 한 줄
    const q0 = bez(0.3), q1 = bez(0.55), q2 = bez(0.8);
    owlPath(g, `M ${q0[0].toFixed(1)} ${q0[1].toFixed(1)} Q ${q1[0].toFixed(1)} ${q1[1].toFixed(1)} ${q2[0].toFixed(1)} ${q2[1].toFixed(1)}`,
      "none", C.cardiganDark, 3, { opacity: 0.55 });

    // 둥근 니트 시보리(커프스): 소매 끝을 포근하게 감싸는 둥근 밴드
    const [ux, uy] = dirEnd;
    const ang = Math.atan2(uy, ux) * 180 / Math.PI;
    const cuffC = [Wr[0] - ux * 6, Wr[1] - uy * 6];
    const cuff = el("g", { transform: `translate(${cuffC[0].toFixed(1)} ${cuffC[1].toFixed(1)}) rotate(${(ang - 90).toFixed(2)})` }, g);
    el("rect", { x: -34, y: -14, width: 68, height: 30, rx: 15, ry: 15, fill: C.cardiganDark, stroke: C.line, "stroke-width": 5 }, cuff);
    [-20, -10, 0, 10, 20].forEach(x => owlPath(cuff, `M ${x} -8 C ${x + 1} -1 ${x + 1} 5 ${x} 10`, "none", "#B8935F", 2.5));

    let hand = null;
    if (spec.hand) {
      const hx = Wr[0] + ux * 12, hy = Wr[1] + uy * 12;
      const a = spec.ang != null ? spec.ang : ang + 90;
      hand = el("g", { transform: `translate(${hx.toFixed(1)} ${hy.toFixed(1)}) rotate(${a})` }, g);
      owlHand(el("g", { transform: "scale(1.22)" }, hand), spec.hand);
      hand.__base = { x: hx, y: hy, ang: a };
      // 커프스가 손목 위에 오도록 다시 맨 앞으로
      g.appendChild(cuff);
    }
    return { g, hand, wave: !!spec.wave };
  }

  function buildOwl(svg, poseName) {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    const C = OWL_C, P = OWL_POSES[poseName] || OWL_POSES.default;
    const uid = "o" + Math.random().toString(36).slice(2, 7);
    const defs = el("defs", {}, svg);
    const rig = { pose: P, eyes: [], lids: [], mouth: [], waveHand: null, bulb: null };

    // ---------- 몸통 (가디건 + 셔츠) ----------
    const body = el("g", {}, svg);
    owlPath(body, "M 160 458 C 100 478 66 540 58 640 L 50 812 L 550 812 L 542 640 C 534 540 500 478 440 458 Z", C.cardigan, C.line, OWL_LW);
    // 니트 세로결
    [120, 170, 430, 480].forEach(x => owlPath(body, `M ${x} 560 L ${x + (x < 300 ? -8 : 8)} 800`, "none", C.cardiganDark, 3, { opacity: 0.5 }));
    owlPath(body, "M 228 456 L 372 456 L 300 652 Z", C.shirt, C.line, 5);
    owlPath(body, "M 300 600 L 300 652", "none", C.shirtShade, 3);
    el("circle", { cx: 300, cy: 572, r: 5, fill: C.shirtShade, stroke: "#CDBFA6", "stroke-width": 2 }, body);
    // 가디건 V넥 시보리
    owlPath(body, "M 222 458 L 300 662 L 378 458", "none", C.line, 30);
    owlPath(body, "M 222 458 L 300 662 L 378 458", "none", C.cardiganDark, 20);
    owlPath(body, "M 300 662 L 300 812", "none", C.line, 26, { "stroke-linecap": "butt" });
    owlPath(body, "M 300 662 L 300 812", "none", C.cardiganDark, 16, { "stroke-linecap": "butt" });
    [712, 772].forEach(y => el("circle", { cx: 300, cy: y, r: 11, fill: C.button, stroke: C.line, "stroke-width": 4 }, body));
    // 셔츠 깃
    owlPath(body, "M 232 452 L 300 520 L 256 548 L 220 470 Z", C.shirt, C.line, 5);
    owlPath(body, "M 368 452 L 300 520 L 344 548 L 380 470 Z", C.shirt, C.line, 5);

    // ---------- 머리 ----------
    const head = el("g", { transform: `rotate(${P.tilt} 300 470)` }, svg);
    // 귀깃
    owlPath(head, "M 140 196 Q 112 150 98 92 L 124 112 L 122 76 L 150 104 Q 186 124 214 140 Z", C.fur, C.line, OWL_LW);
    owlPath(head, "M 460 196 Q 488 150 502 92 L 476 112 L 478 76 L 450 104 Q 414 124 386 140 Z", C.fur, C.line, OWL_LW);
    owlPath(head, "M 140 160 Q 132 132 128 112 M 460 160 Q 468 132 472 112", "none", C.furDark, 4);
    el("ellipse", { cx: 300, cy: 292, rx: 206, ry: 182, fill: C.fur, stroke: C.line, "stroke-width": OWL_LW }, head);
    // 이마 깃털 무늬
    [[300, 142], [256, 158], [344, 158], [212, 182], [388, 182]].forEach(([x, y]) =>
      owlPath(head, `M ${x - 10} ${y} L ${x} ${y + 10} L ${x + 10} ${y}`, "none", C.furDark, 5));
    // 얼굴판
    const face = el("g", {}, head);
    el("circle", { cx: 226, cy: 290, r: 98, fill: C.face }, face);
    el("circle", { cx: 374, cy: 290, r: 98, fill: C.face }, face);
    el("ellipse", { cx: 300, cy: 372, rx: 118, ry: 84, fill: C.face }, face);
    owlPath(face, "M 300 206 L 300 236", "none", C.faceShade, 8);
    // 볼 터치
    el("ellipse", { cx: 168, cy: 372, rx: 28, ry: 15, fill: C.blush, opacity: 0.45 }, head);
    el("ellipse", { cx: 432, cy: 372, rx: 28, ry: 15, fill: C.blush, opacity: 0.45 }, head);
    // 가슴 깃털 (얼굴 아래)
    [[262, 446], [300, 452], [338, 446]].forEach(([x, y]) => owlPath(head, `M ${x - 9} ${y} Q ${x} ${y + 9} ${x + 9} ${y}`, "none", C.faceShade, 4));

    // ---------- 눈 + 눈꺼풀 ----------
    [[226, 288], [374, 288]].forEach(([ex, ey], i) => {
      const cid = `${uid}eye${i}`;
      const cp = el("clipPath", { id: cid }, defs);
      el("circle", { cx: ex, cy: ey, r: 43 }, cp);
      const eg = el("g", {}, head);
      el("circle", { cx: ex, cy: ey, r: 43, fill: "#FFFDF6", stroke: C.line, "stroke-width": 4 }, eg);
      const ball = el("g", { transform: `translate(${P.gaze[0]} ${P.gaze[1]})` }, eg);
      el("circle", { cx: ex, cy: ey, r: 33, fill: C.iris, stroke: C.irisRing, "stroke-width": 4 }, ball);
      el("circle", { cx: ex, cy: ey, r: 20 * (P.pupil || 1), fill: C.pupil }, ball);
      el("circle", { cx: ex - 9, cy: ey - 11, r: 8, fill: "#fff" }, ball);
      el("circle", { cx: ex + 9, cy: ey + 8, r: 4, fill: "#fff", opacity: 0.9 }, ball);
      const lidClip = el("g", { "clip-path": `url(#${cid})` }, eg);
      // 아래 눈꺼풀(위로) + 위 눈꺼풀(아래로)이 가운데서 만나 감김
      const lower = el("g", {}, lidClip);
      owlPath(lower, `M ${ex - 50} ${ey + 110} L ${ex + 50} ${ey + 110} L ${ex + 50} ${ey + 4} Q ${ex} ${ey + 14} ${ex - 50} ${ey + 4} Z`, C.face, "none", 0);
      const upper = el("g", {}, lidClip);
      owlPath(upper, `M ${ex - 50} ${ey - 110} L ${ex + 50} ${ey - 110} L ${ex + 50} ${ey - 2} Q ${ex} ${ey + 16} ${ex - 50} ${ey - 2} Z`, C.faceShade, "none", 0);
      owlPath(upper, `M ${ex - 46} ${ey} Q ${ex} ${ey + 16} ${ex + 46} ${ey}`, "none", C.line, 5);
      owlPath(upper, `M ${ex - 30} ${ey + 9} l -8 9 M ${ex + 30} ${ey + 9} l 8 9`, "none", C.line, 4);
      rig.lids.push({ upper, lower });
    });
    // 안경
    const gl = el("g", {}, head);
    owlPath(gl, "M 162 282 L 98 268 M 438 282 L 502 268", "none", C.line, 7);
    owlPath(gl, "M 288 282 Q 300 268 312 282", "none", C.line, 8);
    [[226, 288], [374, 288]].forEach(([x, y]) => {
      el("circle", { cx: x, cy: y, r: 64, fill: "#FFFFFF", opacity: 0.14 }, gl);
      owlPath(gl, `M ${x - 40} ${y - 26} Q ${x - 30} ${y - 44} ${x - 8} ${y - 50}`, "none", "#FFFFFF", 7, { opacity: 0.6 });
      el("circle", { cx: x, cy: y, r: 64, fill: "none", stroke: C.line, "stroke-width": 9 }, gl);
    });
    // 눈썹 (깃털 모양)
    const [li, lo, ri, ro] = P.brow;
    owlPath(head, `M 180 ${206 + lo} Q 222 ${188 + (li + lo) / 2} 262 ${200 + li}`, "none", C.furDark, 12);
    owlPath(head, `M 420 ${206 + ro} Q 378 ${188 + (ri + ro) / 2} 338 ${200 + ri}`, "none", C.furDark, 12);

    // ---------- 부리 (3단계) ----------
    const beak = el("g", {}, head);
    [14, 28].forEach(dd => {
      const g = el("g", { display: "none" }, beak);
      const top = 352, yb = 394 + dd;
      const cy = (top + yb) / 2, ry = (yb - top) / 2, rx = 30 + dd * 0.28;
      const cid = `${uid}m${dd}`;
      const cp = el("clipPath", { id: cid }, defs);
      el("ellipse", { cx: 300, cy, rx, ry }, cp);
      el("ellipse", { cx: 300, cy, rx, ry, fill: C.mouth }, g);
      el("ellipse", { cx: 300, cy: yb - 6, rx: rx * 0.62, ry: 8 + dd * 0.22, fill: C.tongue, "clip-path": `url(#${cid})` }, g);
      el("ellipse", { cx: 300, cy, rx, ry, fill: "none", stroke: C.line, "stroke-width": 5 }, g);
      // 아래 부리(턱)
      owlPath(g, `M ${300 - rx * 0.82} ${yb - 9} Q 300 ${yb + 15} ${300 + rx * 0.82} ${yb - 9} Q 300 ${yb + 3} ${300 - rx * 0.82} ${yb - 9} Z`, C.beakDark, C.line, 4.5);
      rig.mouth.push(g);
    });
    // 윗부리 (항상 맨 위)
    owlPath(beak, "M 266 336 C 280 321 320 321 334 336 C 333 362 318 388 300 403 C 282 388 267 362 266 336 Z", C.beak, C.line, OWL_LW);
    owlPath(beak, "M 300 330 C 302 356 302 378 300 398", "none", C.beakDark, 3, { opacity: 0.55 });
    owlPath(beak, "M 280 338 Q 290 331 299 333", "none", "#FFFFFF", 5, { opacity: 0.6 });

    // ---------- 팔 (앞) ----------
    const arms = el("g", {}, svg);
    owlArm(arms, P.L);
    const r = owlArm(arms, P.R);
    if (r.wave) rig.waveHand = r.hand;

    // ---------- 아이디어 전구 ----------
    if (P.bulb) {
      const b = el("g", {}, svg);
      const glow = el("circle", { cx: 560, cy: 150, r: 62, fill: C.bulbGlow, opacity: 0.5 }, b);
      el("circle", { cx: 560, cy: 140, r: 38, fill: C.bulb, stroke: C.line, "stroke-width": 5 }, b);
      el("rect", { x: 542, y: 174, width: 36, height: 26, rx: 6, fill: "#B9B2A6", stroke: C.line, "stroke-width": 5 }, b);
      owlPath(b, "M 548 140 Q 560 122 572 140", "none", "#E39A1F", 4);
      [[-62, -10], [-48, -52], [0, -70], [48, -52], [62, -10]].forEach(([dx, dy]) =>
        owlPath(b, `M ${560 + dx * 0.78} ${140 + dy * 0.78} L ${560 + dx} ${140 + dy}`, "none", "#F0A92A", 6));
      rig.bulb = glow;
    }
    return rig;
  }

  // mouthOpen(0~1) → 3단계, t → 깜빡임/손 흔들기
  function updateOwl(rig, t, mouthOpen) {
    if (!rig) return;
    const m = Number(mouthOpen) || 0;
    const level = m < 0.15 ? 0 : (m < 0.55 ? 1 : 2);
    rig.mouth[0].setAttribute("display", level === 1 ? "inline" : "none");
    rig.mouth[1].setAttribute("display", level === 2 ? "inline" : "none");
    // 눈 깜빡임: 3.6초마다 0.12초 동안 눈꺼풀이 내려왔다 올라감
    const ph = t % 3.6;
    const blink = ph < 0.12 ? Math.sin(Math.PI * ph / 0.12) : 0;
    const k = Math.max(rig.pose.lid || 0, blink);
    rig.lids.forEach(l => {
      l.upper.setAttribute("transform", `translate(0 ${(-58 * (1 - k)).toFixed(2)})`);
      l.lower.setAttribute("transform", `translate(0 ${(50 * (1 - k)).toFixed(2)})`);
    });
    if (rig.waveHand) {
      const b = rig.waveHand.__base;
      const w = 14 * Math.sin(t * TAU / 1.1) * (t < 4 ? 1 : 0.35);
      rig.waveHand.setAttribute("transform", `translate(${b.x} ${b.y}) rotate(${(b.ang + w).toFixed(2)})`);
    }
    if (rig.bulb) rig.bulb.setAttribute("opacity", (0.35 + 0.25 * Math.sin(t * TAU / 1.6)).toFixed(3));
  }

  window.OwlRig = { buildOwl, updateOwl, POSES: Object.keys(OWL_POSES), VIEWBOX: "-60 0 720 812" };
})();
