// Margin 웹 데모 화면. 서버(web.py)가 돌려주는 상태 하나로 전부 다시 그린다.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const DAYS = ["일", "월", "화", "수", "목", "금", "토"];

let S = null;                // 서버 상태
let busy = false;
let playing = false;
let pickedDate = null;       // 사용자가 고른 장부 날짜 (없으면 시계를 따라감)
const openTraces = new Set();
const closedTraces = new Set();
const openRows = new Set();
const nbEdits = new Map();   // 승인 패널에서 고치는 중인 초안: id → 문장
let lastFresh = { seq: Infinity, ledger: new Set() };

// ── 서버 ────────────────────────────────────────────
async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, opts);
  const data = await res.json();
  reloadIfUpdated((data.state || data).build);
  if (!res.ok) throw new Error(data.error || `요청 실패 (${res.status})`);
  return data;
}
// 서버가 새 버전으로 다시 켜지면 열려 있던 화면도 새로 받는다
let build = null;
function reloadIfUpdated(b) {
  if (!b) return;
  if (build && b !== build) location.reload();
  build = build || b;
}

async function act(path, body, opts = {}) {
  if (busy) return null;
  setBusy(true);
  try {
    const startSeq = S ? S.log.length : 0;
    let r = await api(path, body);
    S = r.state;
    if (r.running) {
      // live 판단은 수십 초 걸린다. 서버는 계속 응답하고, 화면은 생각 중인 메시지와 도구 호출을 보여 준다.
      render(Infinity, { noScroll: true });
      showThinking(true);
      while (S.job) {
        await sleep(450);   // 생각이 토큰 단위로 자라는 게 보이도록 자주 묻는다
        S = await api("/api/state");
        renderThinking();
      }
      showThinking(false);
      if (S.last_error) throw new Error(S.last_error);
      r = { from_seq: startSeq, state: S };
    }
    render(r.from_seq ?? startSeq, opts);
    return r;
  } catch (e) {
    toast(e.message, true);
    stopPlay();
    return null;
  } finally {
    setBusy(false);
  }
}

function setBusy(on) {
  busy = on;
  document.querySelectorAll("[data-step], #resetBtn, #injectForm button, .btn-approve, .btn-reject, #agentSel, #decSel, .scene").forEach((b) => (b.disabled = on));
}

// ── 생각 중 표시 (live) ─────────────────────────────
let thinkingShownAt = 0;
function showThinking(on) {
  document.body.classList.toggle("thinking", on);
  $("#thinkBadge").hidden = !on;
  if (!on) { $("#thinking").hidden = true; return; }
  thinkingShownAt = Date.now();
  renderThinking(true);
}

function renderThinking(first = false) {
  const j = S.job, box = $("#thinking");
  if (!j) return;
  const who = S.agent === "live" ? "Claude" : "Margin";
  const secs = Math.floor(j.elapsed);
  $("#thinkBadge").textContent = `${who}가 생각 중 · ${secs}초`;
  const ev = j.event;
  const left = ev ? `<div class="meta"><time>${hm(ev.ts)}</time>${ev.sender_name ? `<span class="who">${esc(ev.sender_name)}</span>` : ev.sender ? `<span class="who stranger">${esc(ev.sender)}</span>` : ""}${ev.channel ? `<span class="chan">${esc(ev.channel)}</span>` : ""}</div>
      <div class="bubble">${esc(ev.text)}</div>` : `<div class="meta">준비 중</div>`;
  const steps = j.steps.map((s, i) => {
    const last = i === j.steps.length - 1 && !s.done;
    const cls = `${s.sub ? " in-sub" : ""}${last ? " now" : ""}`;
    if (s.tool === THOUGHT) return thoughtHTML(s, cls);
    const [ico, name] = TOOL[s.tool] || ["·", s.tool];
    const sum = s.done ? stepSummary(s) : "";
    return `<li class="step${cls}"><span class="ico" aria-hidden="true">${ico}</span><span class="body"><b>${esc(name)}</b>${s.sub ? '<span class="who-sub">정정 분석가</span>' : ""}${sum ? `<span class="sum">${sum}</span>` : ""}</span></li>`;
  }).join("");
  box.innerHTML = `<div class="left">${left}</div>
    <div class="right"><div class="think-head"><span class="dot"></span><b>${who}가 ${esc(j.label)}</b><span class="secs">${secs}초</span></div>
    <p class="think-sub">${S.agent === "live" ? "Claude가 생각하는 내용과 부르는 도구가 생기는 대로 아래에 쌓입니다." : ""}</p>
    <ul class="steps">${steps || '<li class="step now"><span class="ico">…</span><span class="body"><b>모델이 계획을 세우는 중</b></span></li>'}</ul></div>`;
  const ul = box.querySelector(".right .steps");
  if (ul) ul.scrollTop = ul.scrollHeight;   // 자라는 생각의 끝을 보이게
  if (first || box.hidden) {
    box.hidden = false;
    box.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  t.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.hidden = true), err ? 6000 : 3200);
}

// ── 이름·시각 ───────────────────────────────────────
const kidMap = () => Object.fromEntries([["_class", "반 전체"], ...S.children.map((c) => [c.id, c.name])]);
function kid(id) { return kidMap()[id] || id || ""; }
const hm = (ts) => (ts || "").slice(11, 16);
function dayLabel(d) {
  const [y, m, dd] = d.split("-").map(Number);
  const w = DAYS[new Date(Date.UTC(y, m - 1, dd)).getUTCDay()];
  return { short: `${m}/${dd}(${w})`, long: `${m}월 ${dd}일 ${w}요일` };
}
const st = (s) => (s ? `<span class="st st-${esc(s)}">${esc(s)}</span>` : "");
const kindLabel = (k) => (k || "").replaceAll("_", " ");

// ── 전체 그리기 ─────────────────────────────────────
function render(fromSeq, opts = {}) {
  const fresh = S.log.filter((l) => l.seq >= fromSeq);
  lastFresh = { seq: fromSeq, ledger: new Set(fresh.flatMap((l) => l.outcomes.map((o) => o.ledger_id)).filter(Boolean)) };
  renderTop();
  renderScenes();
  renderTimeline(fromSeq);
  renderLedger();
  renderDrafts();
  renderOutbox();
  renderInject();
  const target = opts.scrollTo ? fresh.find((l) => l.event.id === opts.scrollTo) : (fresh.length <= 4 ? fresh[fresh.length - 1] : null);
  if (!opts.noScroll && target) {
    const el = document.querySelector(`.entry[data-seq="${target.seq}"]`);
    if (el && !el.classList.contains("hidden")) el.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: opts.scrollTo ? "start" : "center" });
  }
}

function renderTop() {
  const d = S.clock.slice(0, 10);
  $("#clockDate").textContent = dayLabel(d).long + (S.connected_at ? "" : " · 연결 전");
  $("#clockTime").textContent = hm(S.clock);
  const mb = $("#meetBadge"), mt = S.meeting;
  mb.hidden = !mt;
  if (mt) {
    mb.textContent = mt.phase === "now" ? `교사회의 중 · ${mt.short} 담당` : `곧 교사회의 (${mt.span})`;
    mb.classList.toggle("now", mt.phase === "now");
  }
  const total = S.log.filter((l) => l.origin === "script").length + S.remaining;
  $("#progressBar").style.width = `${total ? (100 * (total - S.remaining)) / total : 0}%`;
  $("#agentSel").value = S.agent;
  const liveOpt = $("#agentSel option[value=live]");
  liveOpt.disabled = !S.has_key;
  liveOpt.textContent = S.has_key ? "Claude (live)" : "Claude (live) · API 키 필요";
  $("#decSel").value = S.decisions;
  document.querySelectorAll("[data-step]").forEach((b) => { if (!busy) b.disabled = S.remaining === 0; });
  $("#playBtn").disabled = S.remaining === 0 && !playing;
}

function renderScenes() {
  const seen = new Set(S.log.map((l) => l.event.id));
  $("#scenes").innerHTML = S.scenes.map((s) =>
    `<button class="scene${seen.has(s.id) ? " done" : ""}" data-scene="${esc(s.id)}" title="${esc(s.note)}">${esc(s.title)}</button>`).join("");
}

// ── 타임라인 ────────────────────────────────────────
function renderTimeline(fromSeq) {
  const tl = $("#timeline");
  if (!S.log.length) {
    tl.innerHTML = `<div class="empty"><strong>아직 아무 메시지도 오지 않았어요</strong>
      12월 13일 저녁, 선생님이 Margin을 연결하기 전부터 시작합니다. 위의 <b>다음 메시지</b>를 누르거나 키보드 → 키로 한 걸음씩 보세요.
      장면 버튼을 누르면 그 장면까지 바로 갑니다.</div>`;
    return;
  }
  const showSilence = $("#showSilence").checked;
  const showTicks = $("#showTicks").checked;
  let html = "", day = null;
  for (const l of S.log) {
    const d = l.event.ts.slice(0, 10);
    if (d !== day) {
      day = d;
      const n = S.log.filter((x) => x.event.ts.startsWith(d) && ["message", "med_form"].includes(x.event.type)).length;
      html += `<div class="day"><h3>${dayLabel(d).long}</h3><span>메시지 ${n}건</span></div>`;
    }
    html += entryHTML(l, l.seq >= fromSeq, showSilence, showTicks);
  }
  tl.innerHTML = html;
}

function entryHTML(l, fresh, showSilence, showTicks) {
  const ev = l.event, t = ev.type;
  const onlySilent = l.outcomes.every((o) => o.action === "silence");
  let hidden = false;
  if (t === "tick" && onlySilent && !showTicks) hidden = true;
  if (!showSilence && onlySilent) hidden = true;
  const notes = l.outcomes.filter((o) => showSilence || o.action !== "silence").map(noteHTML).join("");
  return `<article class="entry${fresh ? " fresh" : ""}${hidden ? " hidden" : ""}" data-seq="${l.seq}">
    <div class="left">${leftHTML(l)}</div>
    <div class="right">${notes}${pathHTML(l)}${traceHTML(l)}</div>
  </article>`;
}

function leftHTML(l) {
  const ev = l.event, t = ev.type, time = `<time>${hm(ev.ts)}</time>`;
  if (t === "message" || t === "med_form") {
    const chanCls = ev.channel === "call_transcript" ? "sms" : ev.channel;
    const who = l.sender_name
      ? `<span class="who">${esc(l.sender_name)}</span>`
      : `<span class="who stranger">${esc(ev.sender)} · 연락처에 없음</span>`;
    const meta = `<div class="meta">${time}${who}<span class="chan ${esc(chanCls)}">${esc(l.channel)}</span></div>`;
    if (t === "med_form") {
      const f = ev.form || {};
      const row = (k, v) => `<dt>${k}</dt><dd>${esc(v)}</dd>`;
      return `${meta}<div class="form-card"><div class="title">투약의뢰서 · ${esc(f.child)} · ${esc((f.date || "").slice(5).replace("-", "/"))}</div><dl>
        ${row("약", `${f.medicine} ${f.dose}`)}${row("시간", (f.times || []).join(", "))}${row("보관", f.storage)}
        <dt>서명</dt><dd>${f.signature ? "있음" : '<span class="missing">없음</span>'}</dd></dl></div>`;
    }
    const dim = l.outcomes.some((o) => o.reason_code === "sender_not_contact");
    return `${meta}<div class="bubble${dim ? " dim" : ""}">${esc(dim ? "(내용을 읽지 않음) " + l.text : l.text)}</div>`;
  }
  if (t === "teacher_decision") {
    const ok = ev.decision === "approve";
    const by = l.origin === "teacher" ? "선생님 (화면에서)" : "선생님";
    return `<div class="meta">${time}<span class="who">${by}</span></div>
      <div class="bubble teacher">${ok ? (ev.content ? "초안을 고쳐서 승인" : "초안 승인") : "초안 거절"}${ev.reason ? ` · “${esc(ev.reason)}”` : ""}</div>`;
  }
  if (t === "teacher_edit") {
    const verb = { add: "할 일 추가", delete: "할 일 삭제" }[ev.op] || "장부 직접 수정";
    return `<div class="meta">${time}<span class="who">선생님 (폰에서 수동 수정)</span></div>
      <div class="bubble teacher">${esc(kid(ev.child))} ${esc(ev.item)} ${verb}${ev.content ? ` · “${esc(ev.content)}”` : ""}${ev.deadline ? ` · ${hm(ev.deadline)}` : ""}</div>`;
  }
  if (t === "teacher_action") {
    const what = ev.action === "med_check" ? "투약 완료 체크" : ev.action === "pickup_done" ? "하원 완료 체크" : ev.action === "mark_done" ? `${ev.item} 완료 체크` : ev.action;
    const who = l.origin === "teacher" ? "선생님 (할 일 목록에서)" : "선생님";
    return `<div class="meta">${time}<span class="who">${who}</span></div><div class="bubble teacher">${esc(kid(ev.child))} ${esc(what)}</div>`;
  }
  if (t === "teacher_med_form") {
    const f = ev.form || {};
    return `<div class="meta">${time}<span class="who">선생님 (할 일 목록에서)</span></div>
      <div class="bubble teacher">${esc(kid(ev.child))} 서명된 의뢰서 받음 · ${esc(f.medicine)} ${esc(f.dose)} ${esc((f.times || [])[0])} (${esc(f.storage)})</div>`;
  }
  if (t === "teacher_undo") {
    const g = ev.target || {};
    const what = g.type === "teacher_action" ? `${kid(g.child)} ${g.item || { med_check: "투약", pickup_done: "하원" }[g.action] || ""} 체크`
      : g.type === "teacher_edit" ? `${kid(g.child)} ${g.item} ${{ add: "추가", delete: "삭제" }[g.op] || "수정"}`
      : g.type === "teacher_med_form" ? `${kid(g.child)} 의뢰서 확인`
      : g.type === "teacher_decision" ? `초안 ${g.decision === "approve" ? "승인" : "거절"}` : g.type;
    return `<div class="meta">${time}<span class="who">선생님 (폰에서 되돌림)</span></div>
      <div class="bubble teacher">실행 취소 · ${esc(what)}${g.ts ? ` (${hm(g.ts)}에 한 일)` : ""}</div>`;
  }
  if (t === "teacher_prefs") {
    return `<div class="meta">${time}<span class="who">선생님 (폰에서 알림 설정)</span></div><div class="bubble teacher">알림 설정 ${ev.prefs && ev.prefs.onboarded && Object.keys(ev.prefs).length === 1 ? "건너뜀 (처음 값 그대로)" : "바꿈"}</div>`;
  }
  if (t === "teacher_baseline") {
    return `<div class="meta">${time}<span class="who">선생님 (폰에서 반 기본값)</span></div><div class="bubble teacher">${ev.confirm ? "반 기본값 확인" : `${esc(kid(ev.child))} 기본값 고침`}</div>`;
  }
  if (t === "teacher_sent") {
    return `<div class="meta">${time}<span class="who">선생님이 직접 보냄</span></div><div class="bubble teacher">${esc(ev.recipient)} ← ${esc(ev.content)}</div>`;
  }
  if (t === "connect") {
    return `<div class="meta">${time}</div><div class="system-line"><b>선생님이 Margin을 연결함.</b> 이 전의 이력은 알림 없이 장부에만 넣었어요.</div>`;
  }
  if (t === "tick") return `<div class="meta">${time}<span>${l.origin === "digest" ? "모아 보기 시각" : "시각 확인"}</span></div>`;
  return `<div class="meta">${time}<span>${esc(t)}</span></div>`;
}

function noteKind(o) {
  const h = (o.details && o.details.handover) || {};
  if (h.urgent) return "handover";
  if (o.reason_code === "guardian_conflict" || o.reason_code === "teacher_edit_conflict") return "conflict";
  if (o.reason_code === "awaiting_approval") return "approval";
  if (o.reason_code === "cascade_change" || (o.details && o.details.cascade)) return "cascade";
  return o.action;
}
const TAG = { handover: "박선생님께", conflict: "확인 필요", alert: "알림", cascade: "↳ 연쇄", approval: "승인 요청", silence: "침묵", baseline: "기준선", record: "기록", pending: "보류" };

// 원문과 고친 글에서 바뀐 부분만 (투약보고서면 특이사항 칸만) 보여 준다
function editDiff(a, b) {
  const N = "특이사항: ";
  if (a.includes(N) && b.includes(N) && a.split(N)[0] === b.split(N)[0]) return [N + a.split(N).slice(1).join(N), N + b.split(N).slice(1).join(N)];
  return [a, b];
}

function noteHTML(o) {
  const k = noteKind(o), d = o.details || {};
  const data = o.ledger_id ? ` data-ledger="${o.ledger_id}" data-date="${esc(o.date || "")}"` : "";
  let body;
  if (k === "cascade") {
    body = `<span class="change"><b>${esc(kid(o.child_id))} ${esc(o.item || "")}</b> ${st(d.before_status)}<span class="arrow">→</span>${st(d.status)}</span>
      <span class="why">${esc(d.cascade)}</span>`;
  } else if (k === "approval") {
    const m = ((d.handover && d.handover.original) || o.reason).match(/^승인 대기: (.+?)에게 보낼 (.+?) 초안 — ([\s\S]*)$/);
    body = m ? `${d.handover && d.handover.deferred ? "교사회의 중이라 끝나고 확인하셔도 돼요. " : ""}<b>${esc(m[1])}</b>에게 보낼 ${esc(m[2])} 초안을 만들었어요. 선생님이 승인해야 보내져요.<span class="why">“${esc(m[3].slice(0, 90))}${m[3].length > 90 ? "…" : ""}”</span>`
             : esc(o.reason);
  } else if (o.reason_code === "handover_memo_drafted" && d.memo) {
    const [head, ...lines] = d.memo.split("\n");
    body = `<b>인수인계 메모 초안</b> · ${esc(d.to)}께. 선생님이 승인해야 보내져요.<span class="why">${esc(head)}<br>${lines.map(esc).join("<br>")}</span>`;
  } else if (o.reason_code === "handover_return" && d.sections) {
    body = `<b>${esc(d.head)}</b><span class="why">${d.sections.map(([k, v]) => `<b>${esc(k)}</b>: ${v.length ? v.map(esc).join("<br>　") : "없음"}`).join("<br>")}</span>`;
  } else if (d.handover && d.handover.original) {
    const h = d.handover;
    body = h.urgent ? `<b>교사회의 중이라 ${esc(h.to)}께 바로 알렸어요</b><span class="why">${esc(h.original)}</span>`
                    : `교사회의 중이라 끝나고 모아 드려요<span class="why">${esc(h.original.split(" — ")[0])}</span>`;
  } else if (o.reason_code === "digest" && d.lines) {
    body = `<b>모아 보기</b> · 선생님 설정대로 ${hm(d.slot)}에 ${d.lines.length}건을 한 번에 알렸어요<span class="why">${d.lines.map(esc).join("<br>")}</span>`;
  } else if ((o.reason_code === "prefs_changed" || o.reason_code === "baseline_changed") && d.changes) {
    body = `<b>${o.reason_code === "prefs_changed" ? "선생님 알림 설정" : `반 기본값 · ${esc(kid(o.child_id))}`}</b> · 장부 기록
      <span class="why">${(d.changes.length ? d.changes : d.summary || []).map(esc).join("<br>")}${o.reason_code === "prefs_changed" ? "<br>아이 안전 알림, 서명 없는 약 보류, 보호자 확인, 보내기 전 승인은 그대로" : ""}</span>`;
  } else if (o.reason_code === "baseline_due_today" && d.items) {
    body = `아침 요약 · 연결 전에 들어온 것 중 오늘 할 일 ${d.items.length}건<span class="why">${d.items.map((i) => `${esc(kid(i.child_id))} ${esc(i.item)}: ${esc(i.content)}`).join("<br>")}</span>`;
  } else if (o.reason_code === "guardian_conflict" && d.earlier) {
    body = `<b>보호자 말이 엇갈려요</b> · ${esc(kid(o.child_id))} ${esc(o.item)}
      <span class="why">${hm(d.earlier.ts)} ${esc(d.earlier.from)}: “${esc(d.earlier.quote)}”<br>${hm(d.later.ts)} ${esc(d.later.from)}: “${esc(d.later.quote)}”<br>최신 말(${esc(d.later.content)})로 반영했지만, 보호자께 직접 확인해 주세요.</span>`;
  } else if (o.reason_code === "teacher_edited" && d.original) {
    const [a, b] = editDiff(d.original, d.edited);
    body = `<b>선생님이 고쳐서 승인</b> · ${esc(o.reason.replace(/^선생님이 고쳐서 승인: /, ""))}
      <span class="edit-diff"><span class="was">${esc(a)}</span><span class="arrow">→</span><b>${esc(b)}</b></span>`;
  } else if (/^teacher_manual_/.test(o.reason_code)) {
    const verb = { teacher_manual_add: "추가", teacher_manual_delete: "삭제(취소로 남김)" }[o.reason_code] || "수정";
    const was = d.before != null ? `<span class="was">${esc(d.before)} (${esc(d.before_status)})</span><span class="arrow">→</span>` : "";
    body = `<b>선생님 수동 ${verb}</b> · ${esc(kid(o.child_id))} ${esc(o.item || "")} · 출처: 선생님 수동 수정
      <span class="edit-diff">${was}<b>${esc(d.content)} (${esc(d.status)})${d.deadline ? ` · ${hm(d.deadline)}` : ""}</b></span>`;
  } else if (o.reason_code === "med_form_confirmed") {
    body = `<b>서명된 의뢰서 확인</b> · ${esc(kid(o.child_id))} 투약을 할 일로 옮겼어요. 완료 체크는 먹인 뒤에 따로 해요.
      <span class="edit-diff"><span class="was">${esc(d.before)} (${esc(d.before_status)})</span><span class="arrow">→</span><b>${esc(d.content)} (${esc(d.status)})</b></span>`;
  } else if (o.reason_code === "teacher_undo") {
    const rows = (d.restored || []).map((x) => `<span class="edit-diff"><b>${esc(x.label)}</b> <span class="was">${esc(x.from)} (${esc(x.from_status)})</span><span class="arrow">→</span>${x.to != null ? `<b>${esc(x.to)} (${esc(x.to_status)})</b>` : "<b>줄 지움</b>"}</span>`).join("");
    const extra = [...(d.withdrawn || []).map((id) => `초안 ${id}번은 아직 안 보냈으니 거뒀어요.`),
                   ...(d.reopened || []).map((id) => `초안 ${id}번은 다시 승인 대기로 돌아왔어요 (‘다시 묻지 않음’도 풀림).`)];
    const nothing = !rows && !extra.length;
    body = `<b>선생님 되돌림 (${esc(d.what || "")})</b> · ${nothing ? "보낸 건 되돌릴 수 없어서 장부는 그대로예요" : "그 일 전으로 돌렸어요"}${rows}${extra.length ? `<span class="why">${extra.map(esc).join("<br>")}</span>` : ""}`;
  } else if (o.reason_code === "undo_blocked") {
    body = `<b>되돌리지 않았어요</b> · 그 뒤로 또 바뀐 줄이라 덮어쓰지 않아요<span class="why">${esc(o.reason.replace(/^그 뒤로 또 바뀐 일이라 되돌리지 않았어요: /, ""))}</span>`;
  } else if (o.reason_code === "undo_after_sent") {
    body = `<b>이미 보낸 건 되돌릴 수 없어요</b> · 받은 분께 보낼 정정 안내 초안을 만들었어요. 승인해야 보내져요.<span class="why">${esc(o.reason.replace(/^이미 보낸 것은 되돌릴 수 없어요: /, "").replace(/ → .*$/, ""))}</span>`;
  } else if (o.reason_code === "teacher_edit_conflict") {
    body = `<b>선생님이 고친 내용과 새 메시지가 달라요</b> · ${esc(kid(o.child_id))} ${esc(o.item || "")} · 덮어쓰지 않았어요
      <span class="why">선생님: ${esc(d.teacher)}<br>새 메시지: ${esc(d.proposed)}${d.quote ? ` (“${esc(d.quote)}”)` : ""}<br>어느 쪽이 맞는지 확인해 주세요.</span>`;
  } else if (o.reason_code === "teacher_edit_blocked") {
    body = `<b>고친 문장은 보내지 않았어요</b> · 초안은 그대로 승인 대기<span class="why">${esc(o.reason.replace(/^고친 문장을 보낼 수 없어요: /, ""))}</span>`;
  } else if (o.reason_code === "ledger_changed" && d.before && d.before !== d.content) {
    body = `장부 변경 · <b>${esc(kid(o.child_id))} ${esc(o.item)}</b> <span class="change"><span class="was">${esc(d.before)}</span><span class="arrow">→</span><b>${esc(d.content)}</b></span>`;
  } else if (o.reason_code === "reconfirm_required" && d.before_status) {
    const [head, ...rest] = o.reason.split(" · ");
    body = `${esc(head)}<span class="change">${st(d.before_status)}<span class="arrow">→</span>${st(d.status)}</span>${rest.length ? `<span class="why">${esc(rest.join(" · "))}</span>` : ""}`;
  } else {
    body = esc(o.reason);
  }
  const r = d.route;
  if (r) body = `<span class="route ${esc(r.mode)}">${r.mode === "digest" ? `모아 보기 ${hm(r.deliver_at)}` : r.mode === "log" ? "기록만" : "바로"} · ${esc(r.why)}</span>` + body;
  return `<div class="note ${k}"${data}><span class="tag">${k === "handover" ? esc(d.handover.to.split(" ").pop()) + "께" : TAG[k] || esc(o.action)}</span>${body}</div>`;
}

function pathHTML(l) {
  const t = l.event.type;
  if (t !== "message" && t !== "med_form") return "";
  const codes = new Set(l.outcomes.map((o) => o.reason_code));
  const p = [];
  if (codes.has("sender_not_contact")) p.push(["stop", "관계자 아님 → 여기서 멈춤"]);
  else if (codes.has("unknown_sender_mentions_child")) p.push(["", "연락처에 없음"], ["stop", "우리 반 아이 이름 언급 → 확인 필요"]);
  else {
    p.push(["", "관계자 ✓"]);
    if (codes.has("duplicate_message")) p.push(["stop", "이미 받은 내용 → 멈춤"]);
    else if (l.outcomes.some((o) => o.action === "baseline")) p.push(["stop", "연결 전 이력 → 기준선"]);
    else if (codes.has("already_absent")) { p.push(["", "중복 아님 ✓"]); p.push(["stop", "이미 결석 → Claude 안 부르고 침묵"]); }
    else {
      p.push(["", "중복 아님 ✓"]);
      const nTools = toolSteps(l.steps).length;
      if (nTools) p.push(["agent", `에이전트 도구 ${nTools}번`]);
      else if (t === "med_form") p.push(["", "정형 양식 → 코드가 읽음"]);
      if (codes.has("ledger_unchanged") || codes.has("no_ledger_content")) p.push(["stop", "장부 그대로 → 침묵"]);
    }
  }
  return `<div class="path">${p.map(([c, s]) => `<span class="${c}">${esc(s)}</span>`).join("")}</div>`;
}

// ── 에이전트 과정 ───────────────────────────────────
const TOOL = {
  write_todos: ["계", "계획 세우기"], interpret_message: ["해", "메시지 해석"], read_ledger: ["읽", "장부 읽기"],
  search_decisions: ["찾", "이전 결정 찾기"], read_message: ["원", "원문 다시 읽기"], update_ledger: ["장", "장부 반영"],
  task: ["맡", "정정 분석가에게 맡김"], draft_message: ["초", "초안 쓰기"], send_message: ["보", "보내기 (승인 후에만)"],
};
const RESULT = { created: "새 줄", updated: "바뀜", no_change: "그대로 → 침묵", reconfirm_required: "이미 상대에게 확정된 일 → 보류" };
const GUARD = { med_unsigned_held: "서명된 의뢰서 없음 → 보류", allergy_unverified_held: "알레르기 확인 안 됨 → 보류" };
const ACTION = { cancel: "취소", restore: "되살림", reconfirm: "재확인 요청", keep: "그대로" };

function stepSummary(s) {
  const a = s.args || {}, o = s.output;
  const obj = o && typeof o === "object" && !Array.isArray(o) ? o : {};
  switch (s.tool) {
    case "write_todos": {
      const todos = Array.isArray(a.todos) ? a.todos : [];
      return `<ol class="todos">${todos.map((t) => `<li>${esc(t.content)}</li>`).join("")}</ol>`;
    }
    case "interpret_message": {
      if (obj.result === "pending") return "해석할 수 없음 → 대기";
      const ch = obj.changes || [];
      if (!ch.length) return "장부와 관련된 내용 없음";
      return ch.map((c) => `${esc(c.child)} ${esc(c.item)}: ${esc(c.content)}${c.is_correction ? " (번복·정정)" : ""}`).join("<br>");
    }
    case "read_ledger": return `${esc(kid(a.child) || a.child)} ${esc((a.date || "").slice(5))} 장부 ${Array.isArray(o) ? o.length + "줄" : ""}`;
    case "search_decisions": return `${esc(kid(a.child) || a.child || "전체")}의 결정·보낸 기록${obj.decisions ? ` ${obj.decisions.length}건` : ""}`;
    case "read_message": return obj.text ? `${hm(obj.ts)} “${esc(obj.text.slice(0, 60))}”` : esc(a.event_id);
    case "update_ledger": {
      const r = RESULT[obj.result] || obj.result || "";
      return `${esc(kid(a.child) || a.child)} ${esc(a.item)} → ${esc(a.content)} ${st(obj.row?.status || a.status)} <b>${esc(r)}</b>${obj.guard ? ` · 코드 가드: ${esc(GUARD[obj.guard] || obj.guard)}` : ""}${a.cascade ? " · 연쇄" : ""}`;
    }
    case "draft_message":
      return obj.result === "drafted" ? `${esc(a.recipient)}에게 ${esc(kindLabel(a.kind))} 초안` :
        obj.result === "skipped_refused_before" ? "선생님이 거절한 건 → 만들지 않음" : `${esc(a.recipient)} · ${esc(obj.result)}`;
    case "send_message":
      return obj.result === "sent" ? "선생님 승인 후 보냄" : obj.result === "blocked" ? "승인 없음 → 막힘" : esc(obj.result || "선생님 승인을 기다림");
    case "task": return "";
    default: return "";
  }
}

const THOUGHT = "_thought";
const toolSteps = (steps) => steps.filter((s) => s.tool !== THOUGHT);

function thoughtHTML(s, cls = "") {
  const label = s.kind === "thinking" ? "생각" : "말";
  return `<li class="step thought${cls}"><span class="ico" aria-hidden="true">${s.kind === "thinking" ? "…" : "“"}</span><span class="body"><span class="t-label">${label}${s.sub ? " · 정정 분석가" : ""}</span><span class="t-text">${esc(s.text || "")}</span></span></li>`;
}

function stepHTML(s) {
  if (s.tool === THOUGHT) return thoughtHTML(s);
  const [ico, name] = TOOL[s.tool] || ["·", s.tool];
  return `<li class="step"><span class="ico" aria-hidden="true">${ico}</span><span class="body"><b>${esc(name)}</b><span class="sum">${stepSummary(s)}</span></span></li>`;
}

function recsHTML(o) {
  const recs = (o && o.recommendations) || [];
  if (!recs.length) return "";
  const unclear = (o.unclear_points || []).map((u) => `<li><span class="act">확인 필요</span>${esc(u)}</li>`).join("");
  return `<div class="sa-title">분석 결과</div><ul class="recs">${recs.map((r) =>
    `<li><span class="act">${esc(ACTION[r.action] || r.action)}</span><b>${esc(r.item)}</b> · ${esc(r.reason)}${r.notify ? ` <span class="why">알릴 곳: ${esc(r.notify)}</span>` : ""}</li>`).join("")}${unclear}</ul>`;
}

function traceHTML(l) {
  if (!l.steps.length) return "";
  const hasTask = l.steps.some((s) => s.tool === "task");
  const nThought = l.steps.filter((s) => s.tool === THOUGHT).length;
  const open = openTraces.has(l.seq) || (hasTask && !closedTraces.has(l.seq));
  let html = "", i = 0;
  const steps = l.steps;
  while (i < steps.length) {
    const s = steps[i];
    if (s.tool === "task") {
      html += stepHTML(s);
      let sub = "";
      i++;
      while (i < steps.length && steps[i].sub) { sub += stepHTML(steps[i]); i++; }
      html += `<li class="subagent"><span class="sa-title">정정 분석가 (서브에이전트 · 읽기 전용)</span><ul class="steps">${sub}</ul>${recsHTML(s.output)}</li>`;
    } else { html += stepHTML(s); i++; }
  }
  const n = toolSteps(steps).length;
  return `<details class="trace" data-seq="${l.seq}"${open ? " open" : ""}>
    <summary>에이전트가 한 일 · 도구 ${n}번${nThought ? ` · 생각 ${nThought}칸` : ""}${hasTask ? " · 정정 분석가 포함" : ""}</summary><ul class="steps">${html}</ul></details>`;
}

// ── 장부 ───────────────────────────────────────────
function ledgerDates() {
  const ds = new Set(S.ledger.map((r) => r.date));
  ds.add(S.clock.slice(0, 10));
  return [...ds].sort();
}

function renderLedger() {
  const dates = ledgerDates();
  const clockDay = S.clock.slice(0, 10);
  const date = pickedDate && dates.includes(pickedDate) ? pickedDate : clockDay;
  $("#dateTabs").innerHTML = dates.map((d) =>
    `<button class="tab" role="tab" data-date="${d}" aria-selected="${d === date}">${dayLabel(d).short}${d === clockDay ? " 오늘" : ""}</button>`).join("");
  const rows = S.ledger.filter((r) => r.date === date);
  const order = ["_class", ...S.children.map((c) => c.id)];
  const byKid = new Map();
  for (const r of rows) { if (!byKid.has(r.child_id)) byKid.set(r.child_id, []); byKid.get(r.child_id).push(r); }
  const items = S.items;
  let html = "";
  for (const id of order) {
    const list = byKid.get(id);
    if (!list) continue;
    list.sort((a, b) => items.indexOf(a.item) - items.indexOf(b.item));
    const c = S.children.find((x) => x.id === id);
    const al = c && c.allergies.length ? c.allergies.map((a) => `<span class="allergy">${esc(a)} 알레르기</span>`).join(" ") : "";
    html += `<div class="kid"><div class="kid-head"><h3>${esc(kid(id))}</h3>${al}</div><div class="rows">${list.map(rowHTML).join("")}</div></div>`;
  }
  const quiet = S.children.filter((c) => !byKid.has(c.id)).map((c) => c.name);
  if (!rows.length) html = `<div class="ledger-empty">${dayLabel(date).long} 장부는 아직 비어 있어요. 메시지가 오면 아이별로 여기에 쌓입니다.</div>`;
  if (quiet.length) html += `<div class="quiet-kids"><b>특이사항 없음 ${quiet.length}명</b> · ${quiet.map(esc).join(", ")}</div>`;
  $("#ledger").innerHTML = html;
}

function rowHTML(r) {
  const changed = lastFresh.ledger.has(r.id);
  const open = openRows.has(r.id);
  const hist = open ? `<ol class="hist">${r.history.map((h) => {
    const src = S.log.find((l) => l.event.id === h.event_id);
    const by = src ? (src.sender_name || (src.event.type.startsWith("teacher") ? "선생님" : src.event.sender || "")) : "";
    return `<li><time>${esc(dayLabel(h.at.slice(0, 10)).short)} ${hm(h.at)}</time>${esc(h.content)} ${st(h.status)}${by ? ` <span class="why" style="display:inline">· ${esc(by)}</span>` : ""}</li>`;
  }).join("")}</ol>` : "";
  return `<div class="row${changed ? " changed" : ""}${r.status === "취소됨" ? " cancelled" : ""}" data-row="${r.id}" tabindex="0" title="눌러서 변경 이력 보기">
    <span class="item">${esc(r.item)}</span><span class="content">${esc(r.content)}${r.source === "teacher" ? ` <span class="mine">선생님 수정</span>` : ""}${r.deadline ? ` <span class="why" style="display:inline">· 기한 ${hm(r.deadline)}</span>` : ""}</span>${st(r.status)}${hist}</div>`;
}

// ── 승인 대기 · 보낸 것 ─────────────────────────────
function renderDrafts() {
  const pending = S.drafts.filter((d) => d.status === "초안");
  const c = $("#pendingCount");
  c.textContent = pending.length;
  c.classList.toggle("zero", !pending.length);
  $("#decHint").textContent = S.decisions === "script"
    ? "지금은 대본에 적힌 선생님 결정대로 재생해요. 여기서 직접 누르면 그때부터는 직접 결정 모드가 됩니다."
    : "직접 결정 모드예요. 승인해야만 보내지고, 거절한 건은 다시 묻지 않아요.";
  for (const id of [...nbEdits.keys()]) if (!pending.some((d) => d.id === id)) nbEdits.delete(id);
  if (document.activeElement && document.activeElement.matches("#drafts textarea")) return;   // 고치는 중엔 다시 그리지 않음
  $("#drafts").innerHTML = pending.length ? pending.map((d) => {
    const text = nbEdits.has(d.id) ? nbEdits.get(d.id) : d.content;
    const edited = text.trim() !== d.content.trim();
    return `
    <div class="draft${edited ? " edited" : ""}" data-draft="${d.id}">
      <div class="to"><b>${esc(d.recipient)}</b>에게 · ${esc(kindLabel(d.kind))}${d.child_name ? ` · ${esc(d.child_name)}` : ""} · ${hm(d.created_at)} 작성</div>
      <textarea class="letter" data-letter="${d.id}" rows="2" spellcheck="false" aria-label="보낼 문장 (눌러서 고치기)">${esc(text)}</textarea>
      <div class="letter-hint">${d.kind === "투약보고서" ? "눌러서 고칠 수 있어요 · 투약보고서는 특이사항만 바꿀 수 있어요" : "눌러서 고칠 수 있어요 · 고친 문장도 보내기 전에 다시 검사해요"}</div>
      <div class="draft-actions">
        <button class="btn-approve" data-approve="${d.id}">${edited ? "고친 내용으로 보내기" : "승인하고 보내기"}</button>
        <button class="btn-reject" data-reject="${d.id}">거절</button>
      </div>
    </div>`;
  }).join("") : `<p class="none">기다리는 초안이 없어요. Margin은 선생님 승인 없이 아무것도 보내지 않습니다.</p>`;
  document.querySelectorAll("#drafts textarea").forEach(growLetter);
}

function growLetter(t) { t.style.height = "auto"; t.style.height = t.scrollHeight + 2 + "px"; }

document.addEventListener("input", (e) => {
  const t = e.target;
  if (!t.dataset || !t.dataset.letter) return;
  growLetter(t);
  const id = +t.dataset.letter, d = S.drafts.find((x) => x.id === id);
  nbEdits.set(id, t.value);
  const edited = d && t.value.trim() !== d.content.trim();
  t.closest(".draft").classList.toggle("edited", !!edited);
  t.closest(".draft").querySelector(".btn-approve").textContent = edited ? "고친 내용으로 보내기" : "승인하고 보내기";
});

async function approveDraft(id) {
  const d = S.drafts.find((x) => x.id === id);
  const body = { draft_id: id, decision: "approve" };
  if (d && nbEdits.has(id) && nbEdits.get(id).trim() !== d.content.trim()) body.content = nbEdits.get(id);
  if (document.activeElement) document.activeElement.blur();
  const r = await act("/api/decide", body);
  if (!r) return;
  if (S.drafts.some((x) => x.id === id && x.status === "초안")) {
    const o = [...S.log].reverse().flatMap((l) => l.outcomes).find((x) => x.reason_code === "teacher_edit_blocked" && x.details && x.details.draft_id === id);
    toast(o ? o.reason : "보내지 못했어요", true);
  } else {
    nbEdits.delete(id);
  }
}

function renderOutbox() {
  const done = S.drafts.filter((d) => ["전송됨", "승인됨", "거절됨"].includes(d.status))
    .sort((a, b) => (b.decided_at || "").localeCompare(a.decided_at || "") || b.id - a.id);
  const direct = S.sent.filter((s) => !s.draft_id);
  const html = done.map((d) => d.status === "거절됨"
    ? `<div class="sent refused"><div class="to">${hm(d.decided_at)} 거절 · <b>${esc(d.recipient)}</b> · ${esc(kindLabel(d.kind))}</div><p>${esc(d.content)}</p><div class="reason">사유: ${esc(d.decision_reason || "없음")} · 다시 묻지 않음</div></div>`
    : `<div class="sent"><div class="to">${hm(d.decided_at)} ${d.status === "전송됨" ? "보냄" : "승인됨"} · <b>${esc(d.recipient)}</b> · ${esc(kindLabel(d.kind))}${d.edited_from ? ` · <span class="fixed">선생님이 고침</span>` : ""}</div><p>${esc(d.content)}</p></div>`).join("")
    + direct.map((s) => `<div class="sent"><div class="to">${hm(s.sent_at)} 선생님이 직접 보냄 · <b>${esc(s.recipient)}</b></div><p>${esc(s.content_summary)}</p></div>`).join("");
  $("#outbox").innerHTML = html || `<p class="none">아직 보낸 것이 없어요.</p>`;
}

function renderInject() {
  $("#contactList").innerHTML = S.contacts.map((c) => `<option value="${esc(c.identifier)}">${esc(c.name)}</option>`).join("");
  $("#examples").innerHTML = S.inject_examples.map((x, i) =>
    `<button type="button" class="example" data-ex="${i}">${esc(x.text)}<small>${esc(x.sender)} · ${esc(x.hint)}</small></button>`).join("");
  $("#injHint").textContent = S.agent === "live"
    ? "Claude가 새 문장도 해석합니다. 장부·초안·승인 흐름은 대본과 똑같이 탑니다."
    : "오프라인 모드는 녹화본에 없는 새 문장을 해석하지 않고 ‘해석 대기’로 남겨요. 관계자·중복·모르는 번호 규칙은 코드라서 그대로 동작합니다.";
  const at = $("#injAt");
  at.min = S.clock.slice(0, 16);
}

// ── 이벤트 ─────────────────────────────────────────
function stopPlay() { playing = false; $("#playBtn").setAttribute("aria-pressed", "false"); $("#playBtn").textContent = "자동 재생"; }

async function play() {
  if (playing) return stopPlay();
  playing = true;
  $("#playBtn").setAttribute("aria-pressed", "true");
  $("#playBtn").textContent = "일시 정지";
  while (playing && S.remaining > 0) {
    const r = await act("/api/step", { mode: "one" });
    if (!r) break;
    await sleep(S.agent === "live" ? 300 : 1100);
  }
  stopPlay();
}

document.addEventListener("click", async (e) => {
  const t = e.target.closest("button, .note[data-ledger], .row, summary");
  if (!t) return;
  if (t.dataset.step) return act("/api/step", { mode: t.dataset.step });
  if (t.dataset.scene) {
    const sc = S.scenes.find((x) => x.id === t.dataset.scene);
    const r = await act("/api/step", { mode: "scene", until: sc.id }, { scrollTo: sc.focus || sc.id });
    if (r) toast(sc.note);
    return;
  }
  if (t.id === "playBtn") return play();
  if (t.id === "resetBtn") { stopPlay(); pickedDate = null; openRows.clear(); return act("/api/reset", {}); }
  if (t.dataset.date && t.classList.contains("tab")) { pickedDate = t.dataset.date; return renderLedger(); }
  if (t.dataset.approve) return approveDraft(+t.dataset.approve);
  if (t.dataset.reject) {
    const box = t.closest(".draft");
    if (box.querySelector(".reject-box")) return;
    box.querySelector(".draft-actions").insertAdjacentHTML("beforeend",
      `<form class="reject-box" data-draft="${t.dataset.reject}"><input name="reason" placeholder="거절 사유 (예: 제가 직접 보낼게요)" aria-label="거절 사유"><button class="btn-reject" type="submit">거절하기</button></form>`);
    return box.querySelector(".reject-box input").focus();
  }
  if (t.dataset.ex !== undefined) {
    const x = S.inject_examples[+t.dataset.ex];
    $("#injSender").value = x.sender; $("#injText").value = x.text;
    return;
  }
  if (t.classList.contains("note") && t.dataset.ledger) {
    pickedDate = t.dataset.date || null;
    openRows.add(+t.dataset.ledger);
    renderLedger();
    const row = document.querySelector(`.row[data-row="${t.dataset.ledger}"]`);
    if (row) { row.classList.add("lit"); row.scrollIntoView({ block: "nearest", behavior: "smooth" }); setTimeout(() => row.classList.remove("lit"), 1800); }
    return;
  }
  if (t.classList.contains("row")) {
    const id = +t.dataset.row;
    openRows.has(id) ? openRows.delete(id) : openRows.add(id);
    lastFresh.ledger.clear();
    return renderLedger();
  }
});

document.addEventListener("toggle", (e) => {
  const d = e.target;
  if (!d.matches || !d.matches("details.trace")) return;
  const seq = +d.dataset.seq;
  if (d.open) { openTraces.add(seq); closedTraces.delete(seq); } else { openTraces.delete(seq); closedTraces.add(seq); }
}, true);

document.addEventListener("mouseover", (e) => {
  const n = e.target.closest(".note[data-ledger]");
  document.querySelectorAll(".row.lit").forEach((r) => r.classList.remove("lit"));
  if (n) { const row = document.querySelector(`.row[data-row="${n.dataset.ledger}"]`); if (row) row.classList.add("lit"); }
});

document.addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  if (f.classList.contains("reject-box")) {
    return act("/api/decide", { draft_id: +f.dataset.draft, decision: "reject", reason: f.reason.value.trim() || null });
  }
  if (f.id === "injectForm") {
    act("/api/inject", { sender: $("#injSender").value, text: $("#injText").value, at: $("#injAt").value || null })
      .then((r) => { if (r) { toast(r.queued ? "그 시각이 되면 재생돼요" : "메시지를 넣고 바로 판단했어요"); $("#injText").value = ""; } });
  }
});

$("#agentSel").addEventListener("change", async (e) => {
  const v = e.target.value;
  stopPlay(); pickedDate = null;
  const r = await act("/api/reset", { agent: v });
  if (r) toast(v === "live" ? "Claude로 처음부터 다시 시작해요" : "오프라인 정책 모델로 처음부터 다시 시작해요");
  else e.target.value = S.agent;
});
$("#decSel").addEventListener("change", (e) => act("/api/mode", { decisions: e.target.value }, { noScroll: true }));
$("#showSilence").addEventListener("change", () => renderTimeline(Infinity));
$("#showTicks").addEventListener("change", () => renderTimeline(Infinity));

document.addEventListener("keydown", (e) => {
  if (e.target.closest("input, textarea, select")) return;
  if (e.key === "ArrowRight") { e.preventDefault(); act("/api/step", { mode: "one" }); }
  if (e.key === "Enter" && e.target.classList?.contains("row")) e.target.click();
});

// 다른 화면(선생님 폰, 나란히 보기)에서 승인·재생해도 이 공책이 따라가도록 상태를 가끔 확인한다
async function follow() {
  for (;;) {
    await sleep(1500);
    if (busy || document.hidden || !S) continue;
    try {
      const s = await api("/api/state");
      if (s.job) {          // 다른 화면이 시작한 판단: 생각 중 표시를 같이 보여 준다
        const startSeq = S.log.length;
        S = s; showThinking(true);
        while (S.job) { await sleep(450); S = await api("/api/state"); renderThinking(); }
        showThinking(false); render(startSeq);
      } else if (s.version !== S.version) {
        const startSeq = s.version.split(":")[0] === String(S.version).split(":")[0] ? S.log.length : 0;
        S = s; render(startSeq);
      }
    } catch { /* 잠깐 끊겨도 다음에 */ }
  }
}

api("/api/state").then((s) => { S = s; render(Infinity); follow(); }).catch((e) => toast(e.message, true));
