// Margin 선생님 폰 화면. 공책 화면과 같은 서버 상태(/api/state)를 보고, 선생님에게 필요한 것만 보여 준다.
// 침묵한 메시지는 숫자로만, 알림은 몇 개만, 보낼 것은 밀어서(또는 버튼으로) 승인·거절.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const hm = (ts) => (ts || "").slice(11, 16);
const DAYS = ["일", "월", "화", "수", "목", "금", "토"];
const params = new URLSearchParams(location.search);
if (params.has("frame")) document.body.classList.add("framed");

let S = null;
let busy = false;
let seen = null;            // 이미 본 알림 (새 알림이면 배너)
let lastVersion = null;
let lastJob = false;
const openMsgs = new Set();
const edits = new Map();    // 선생님이 카드에서 고치는 중인 초안: id → 문장 (새로 그려도 지워지지 않게)
const MED_NOTE = "특이사항: ";
const NOTE_CHIPS = ["없음", "반만 먹었어요", "먹고 조금 토했어요", "잘 먹었어요", "먹기 싫어해서 나눠서 먹였어요"];

// ── 서버 ────────────────────────────────────────────
async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, opts);
  const data = await res.json();
  reloadIfUpdated((data.state || data).build);
  if (!res.ok) throw new Error(data.error || `요청 실패 (${res.status})`);
  return data;
}
// 서버가 새 버전으로 다시 켜지면 열려 있던 화면도 새로 받는다 (옛 화면이 새 서버와 어긋나지 않게)
let build = null;
function reloadIfUpdated(b) {
  if (!b) return;
  if (build && b !== build) location.reload();
  build = build || b;
}

async function act(path, body) {
  if (busy) return null;
  busy = true;
  document.querySelectorAll(".pill").forEach((b) => (b.disabled = true));
  try {
    let r = await api(path, body);
    S = r.state; render();
    while (S.job) { await sleep(700); S = await api("/api/state"); render(); }
    if (S.last_error) throw new Error(S.last_error);
    return r;
  } catch (e) {
    hud(e.message, "no");
    return null;
  } finally {
    busy = false;
    render();
  }
}

async function poll() {
  for (;;) {
    await sleep(1200);
    if (busy || document.hidden) continue;
    try {
      const s = await api("/api/state");
      if (s.version !== lastVersion || !!s.job !== lastJob || s.job) { S = s; render(); }
    } catch { /* 서버가 잠깐 끊겨도 다음에 다시 */ }
  }
}

// ── 이름·날짜 ───────────────────────────────────────
const kidName = (id) => (id === "_class" ? "반 전체" : (S.children.find((c) => c.id === id) || {}).name || id || "");
function dayLong(d) {
  const [y, m, dd] = d.split("-").map(Number);
  return `${m}월 ${dd}일 ${DAYS[new Date(Date.UTC(y, m - 1, dd)).getUTCDay()]}요일`;
}
const isMsg = (l) => l.event.type === "message" || l.event.type === "med_form";
const ITEM_ICO = { 투약: ["med", "약"], 하원: ["pick", "하"], 출석: ["att", "출"], 대체식: ["food", "식"], 일반업무: ["cls", "반"] };
const KIND = {
  조리실_취소: "대체식 취소 알리기", 조리실_재준비: "대체식 다시 부탁하기", 투약보고서: "투약보고서 보내기",
  의뢰서_요청: "투약의뢰서 부탁하기", 원재료_확인: "간식 원재료 물어보기", 하원_확인: "하원 보호자 확인하기", 인수인계: "인수인계 메모 보내기",
};

// ── 알림 만들기: 공책의 판단 기록 → 선생님이 읽을 카드 ──
const isCascade = (o) => o.reason_code === "cascade_change" || !!(o.details && o.details.cascade);
const SKIP = new Set(["awaiting_approval", "handover_memo_drafted"]);   // 결정할 일 카드로 보여 준다

function stripRoute(reason) {
  return reason.replace(/^.*?\(교사회의 중\) · /, "").replace(/^교사회의 중이라 .*? · /, "");
}
function afterColon(reason) {
  const i = reason.indexOf(": ");
  return i >= 0 ? reason.slice(i + 2) : reason;
}

function cardFor(o, l) {
  const d = o.details || {}, kid = kidName(o.child_id), item = o.item || "";
  const [cls, ch] = ITEM_ICO[item] || ["cls", "M"];
  const c = { key: `${l.seq}:${o.reason_code}:${o.ledger_id || ""}`, ts: o.ts, ico: cls, ch, title: `${kid} ${item}`.trim(), body: "", quote: "", chips: [], also: [], cls: "" };
  const reason = stripRoute(o.reason);
  if (l.sender_name && isMsg(l)) c.quote = `${l.sender_name}: “${l.text}”`;
  switch (o.reason_code) {
    case "baseline_due_today":
      Object.assign(c, { ico: "sum", ch: "오늘", title: `오늘 할 일 ${d.items ? d.items.length : ""}건`, quote: "어제 연결 전에 받아 둔 것 중 오늘 챙길 일이에요." });
      c.list = (d.items || []).map((i) => `${kidName(i.child_id)} ${i.item} · ${i.content}`);
      break;
    case "handover_return":
      Object.assign(c, { ico: "meet", ch: "회", title: "교사회의 끝 · 그동안 있었던 일" });
      c.list = (d.sections || []).filter(([, xs]) => xs.length).map(([name, xs]) => `<b>${esc(name)}</b> ${xs.length}건 · ${xs.map(esc).join(" / ")}`);
      c.listHTML = true;
      break;
    case "ledger_changed":
      c.bodyHTML = d.before && d.before !== d.content
        ? `<span class="chg"><span class="was">${esc(d.before)}</span><span>→</span><b>${esc(d.content)}</b></span>` : esc(d.content || afterColon(reason));
      break;
    case "overdue":
      c.title = `${kid} ${item} · 시간이 지났어요`;
      c.body = `${hm(d.deadline)} ${d.content || ""} · 아직 체크하지 않았어요`;
      c.cls = "warn-soft";
      break;
    case "guardian_conflict":
      Object.assign(c, { ico: "warn", ch: "!", title: `${kid} ${item} · 보호자 말이 엇갈려요`, cls: "conflict", quote: "" });
      c.bodyHTML = d.earlier ? `${hm(d.earlier.ts)} ${esc(d.earlier.from)} “${esc(d.earlier.quote)}”<br>${hm(d.later.ts)} ${esc(d.later.from)} “${esc(d.later.quote)}”` : esc(reason);
      c.chips.push(["red", "보호자께 직접 확인해 주세요"]);
      break;
    case "teacher_edit_conflict":
      Object.assign(c, { ico: "warn", ch: "!", title: `${kid} ${item} · 선생님이 고친 내용과 달라요`, cls: "conflict" });
      c.bodyHTML = `선생님: <b>${esc(d.teacher)}</b><br>새 메시지: ${esc(d.proposed)}`;
      c.chips.push(["red", "덮어쓰지 않았어요 · 할 일에서 확인해 주세요"]);
      break;
    case "unknown_sender_mentions_child":
      Object.assign(c, { ico: "warn", ch: "?", title: `${kid} 하원 · 모르는 번호예요` });
      c.body = "보호자가 확인해 줄 때까지 아이를 보내지 않아요.";
      c.quote = `${d.sender || l.event.sender}: “${d.quote || l.text}”`;
      break;
    case "pickup_other_guardian_held":
      Object.assign(c, { ico: "warn", ch: "?", title: `${kid} 하원 · ${kid} 보호자 확인이 필요해요` });
      c.body = `${d.from || ""} 말만으로는 아이를 보내지 않아요.`;
      break;
    case "pickup_reply_unclear":
      Object.assign(c, { ico: "warn", ch: "?", title: `${kid} 하원 · 답이 분명하지 않아요` });
      c.body = "확인될 때까지 아이를 보내지 않아요. 한 번 더 물어볼게요.";
      break;
    case "pickup_confirmed_by_guardian":
      Object.assign(c, { ico: "pick", ch: "하", title: `${kid} 하원 · 보내도 돼요` });
      c.body = afterColon(reason).replace(/ — .*$/, "");
      break;
    case "pickup_denied_by_guardian":
      Object.assign(c, { ico: "warn", ch: "하", title: `${kid} 하원 · 보내지 마세요` });
      c.body = afterColon(reason).replace(/ — .*$/, "");
      break;
    case "pickup_unregistered_notified":
      c.body = `${d.content || ""} · 등록된 보호자가 미리 알려 줬어요`;
      break;
    case "med_form_incomplete": case "med_unsigned_held": case "allergy_unverified_held":
      c.title = `${kid} ${item} · 확인될 때까지 보류`;
      c.body = d.content || afterColon(reason);
      break;
    case "reconfirm_required":
      c.title = `${kid} ${item} · 다시 확인이 필요해요`;
      c.body = (d.cascade || afterColon(reason));
      break;
    default:
      c.body = reason.replace(/^장부 변경: \S+ \d\d-\d\d \S+ (· |→ )/, "");
  }
  if (d.handover && d.handover.urgent) c.chips.push(["cover", `${(d.handover.to || "박선생님").split(" ").pop()}께도 바로 알렸어요`]);
  if (d.handover && d.handover.deferred) c.chips.push(["cover", "회의 끝나고 봐도 돼요"]);
  return c;
}

function cascadeLine(o) {
  const d = o.details || {};
  const st = d.before_status && d.status && d.before_status !== d.status ? ` <span class="was">${esc(d.before_status)}</span> → <b>${esc(d.status)}</b>` : "";
  return `<div><b>${esc(kidName(o.child_id))} ${esc(o.item || "")}</b>${st} · ${esc(d.cascade || "")}</div>`;
}

function buildFeed() {
  const cards = [];
  for (const l of S.log) {
    let parent = null;
    for (const o of l.outcomes) {
      if (o.action === "alert" && !SKIP.has(o.reason_code)) {
        if (isCascade(o) && parent) { parent.also.push(cascadeLine(o)); continue; }
        parent = cardFor(o, l);
        if (isCascade(o)) { parent.title = `${kidName(o.child_id)} ${o.item} · 함께 바뀐 일`; parent.bodyHTML = cascadeLine(o); }
        cards.push(parent);
      } else if (o.action === "record" && (o.reason_code === "sent" || o.reason_code === "teacher_refused")) {
        const sent = o.reason_code === "sent";
        const m = o.reason.match(/^전송: (.+?) ← ([\s\S]*)$/);
        const fixed = sent && l.outcomes.some((x) => x.reason_code === "teacher_edited" && x.details && o.details && x.details.draft_id === o.details.draft_id);
        cards.push({ key: `${l.seq}:${o.reason_code}:${o.details && o.details.draft_id}`, ts: o.ts, small: true, ico: "sent", ch: sent ? "✓" : "–", also: [], chips: fixed ? [["edit", "선생님이 고침"]] : [],
          title: sent ? `${m ? m[1] : ""}에게 ${fixed ? "고쳐서 " : ""}보냈어요` : "보내지 않았어요",
          body: sent ? (m ? m[2] : "") : o.reason.replace(/^.*?사유: /, "사유: ") });
      }
    }
  }
  return cards;
}

// ── 그리기 ─────────────────────────────────────────
function render() {
  if (!S) return;
  lastVersion = S.version; lastJob = !!S.job;
  const today = S.clock.slice(0, 10);
  $("#sbTime").textContent = String(+hm(S.clock).slice(0, 2)) + hm(S.clock).slice(2);
  $("#today").textContent = `${dayLong(today)} · ${hm(S.clock)}`;
  $("#today2").textContent = dayLong(today);
  $("#liveDot").hidden = !S.job;

  const todays = S.log.filter((l) => l.event.ts.startsWith(today));
  const msgs = todays.filter(isMsg);
  const quiet = msgs.filter((l) => l.outcomes.every((o) => o.action === "silence" || o.action === "baseline"));
  const feed = buildFeed();
  // 알림 수는 메시지(이벤트) 단위: 한 메시지에서 나온 연쇄·후속은 한 번의 알림으로 센다
  const todayAlerts = [...new Set(feed.filter((c) => !c.small && c.ts.startsWith(today)).map((c) => c.key.split(":")[0]))];

  // 오늘의 숫자: 이 화면의 요점 (읽은 메시지는 많고, 알린 것은 적다)
  $("#summary").innerHTML = S.log.length ? `<div class="stats">
      <p>오늘 메시지 <b>${msgs.length}개</b>를 읽고, 알림은 <b>${todayAlerts.length}개</b>만 보냈어요.</p>
      <div class="stat-row">
        <div class="stat"><strong>${msgs.length}</strong><span>받은 메시지</span></div>
        <div class="stat alerts"><strong>${todayAlerts.length}</strong><span>알림</span></div>
        <div class="stat quiet"><strong>${quiet.length}</strong><span>조용히 넘김</span></div>
      </div></div>` : "";

  $("#meeting").innerHTML = S.meeting ? `<div class="meeting"><span class="dot"></span><span>${S.meeting.phase === "now"
    ? `교사회의 중 (${esc(S.meeting.span)}) · 급한 일은 ${esc(S.meeting.short || "박선생님")}께 바로 가요`
    : `곧 교사회의 (${esc(S.meeting.span)}) · 인수인계 메모를 준비했어요`}</span></div>` : "";

  const j = S.job;
  $("#working").innerHTML = j ? `<div class="working"><span class="spinner"></span><span>${j.event && j.event.sender_name ? `${esc(j.event.sender_name)} 메시지를 ` : "새 메시지를 "}읽는 중이에요${S.agent === "live" ? ` · ${Math.floor(j.elapsed)}초` : ""}</span></div>` : "";

  renderDecisions();
  renderFeed(feed);
  $("#quiet").innerHTML = S.log.length ? `<div class="group-title"><span>조용히 넘긴 것</span></div>
    <div class="group"><button class="row-link" id="quietBtn"><span class="ico">${quiet.length}</span><span>오늘 조용히 넘긴 메시지 <em>${quiet.length}개</em></span><i class="chev"></i></button></div>
    <p class="group-foot">광고, 단톡방, 같은 내용 재전송, 인사처럼 장부가 바뀌지 않는 메시지예요. 넘긴 이유는 모두 기록해 둬요.</p>` : "";

  renderToday(today);
  renderDays(today);
  if (!S.log.length) {
    $("#feed").innerHTML = `<div class="empty"><strong>아직 조용해요</strong>장부가 바뀌는 메시지가 오면 여기에 알려 드릴게요.<br>왼쪽 위 <b>데모</b>에서 하루를 재생해 보세요.</div>`;
  }
}

function isEdited(d) { return edits.has(d.id) && edits.get(d.id).trim() !== d.content.trim(); }

function editorHTML(d) {
  const text = edits.get(d.id);
  if (d.kind === "투약보고서" && d.content.includes(MED_NOTE)) {
    // 공식 서류: 의뢰서에서 옮긴 칸은 그대로, 특이사항만 바로 고친다
    const head = d.content.split(MED_NOTE)[0];
    const note = text.includes(MED_NOTE) ? text.split(MED_NOTE).slice(1).join(MED_NOTE) : "";
    return `<div class="editor med">
        <p class="msg locked"><span class="lock" aria-hidden="true"></span>${esc(head.trim().replace(/\s*·$/, ""))}</p>
        <label class="note-field"><span>특이사항</span>
          <textarea rows="1" data-note="${d.id}" enterkeyhint="done" placeholder="없음">${esc(note)}</textarea></label>
        <div class="note-chips">${NOTE_CHIPS.map((c) => `<button class="note-chip${note.trim() === c ? " on" : ""}" data-chip="${d.id}" data-v="${esc(c)}">${esc(c)}</button>`).join("")}</div>
        <p class="edit-foot">약·용량·시각·보관은 의뢰서에서 옮긴 칸이라 바꿀 수 없어요. <button class="link" data-revert="${d.id}">원래대로</button></p>
      </div>`;
  }
  return `<div class="editor">
      <textarea class="msg edit" data-edit="${d.id}" rows="3">${esc(text)}</textarea>
      <p class="edit-foot">보내기 전에 한 번 더 검사해요. <button class="link" data-revert="${d.id}">원래대로</button></p>
    </div>`;
}

function renderDecisions() {
  const pending = S.drafts.filter((d) => d.status === "초안");
  const badge = $("#tabBadge");
  badge.hidden = !pending.length; badge.textContent = pending.length;
  for (const id of [...edits.keys()]) if (!pending.some((d) => d.id === id)) edits.delete(id);
  // 선생님이 글을 쓰는 중이면 카드를 다시 그리지 않는다 (커서·키보드가 날아가지 않게)
  if ($("#decisions").contains(document.activeElement) && document.activeElement.matches("textarea")) return;
  if (!pending.length) { $("#decisions").innerHTML = ""; return; }
  const src = (d) => S.log.find((l) => l.outcomes.some((o) => o.details && o.details.draft_id === d.id && o.reason_code !== "sent"));
  $("#decisions").innerHTML = `<div class="group-title"><b>지금 결정할 일</b><span>${pending.length}건</span></div>` +
    pending.map((d) => {
      const l = src(d);
      const why = l && isMsg(l) ? `${esc(l.sender_name || l.event.sender)}: “${esc(l.text.slice(0, 70))}${l.text.length > 70 ? "…" : ""}”` : "";
      const editing = edits.has(d.id);
      return `<div class="decision-wrap" data-wrap="${d.id}">
        <div class="swipe-bg"><span class="yes">보내기</span><span class="no">거절</span></div>
        <article class="decision${editing ? " editing" : ""}${isEdited(d) ? " edited" : ""}" data-draft="${d.id}">
          <div class="to"><span><b>${esc(d.recipient)}</b>에게${d.child_name ? ` · ${esc(d.child_name)}` : ""}</span><span>${hm(d.created_at)}</span></div>
          <h3>${esc(KIND[d.kind] || (d.kind || "").replaceAll("_", " "))}<span class="edited-tag">고침</span></h3>
          ${editing ? editorHTML(d) : `<p class="msg${openMsgs.has(d.id) ? " open" : ""}" data-open="${d.id}" role="button" aria-label="눌러서 고치기">${esc(d.content)}<span class="pencil">눌러서 고치기</span></p>`}
          ${why ? `<p class="why">${why}</p>` : ""}
          <div class="actions"><button class="pill gray" data-reject="${d.id}">거절</button><button class="pill blue" data-approve="${d.id}">${isEdited(d) ? "고친 내용으로 보내기" : "승인하고 보내기"}</button></div>
        </article></div>`;
    }).join("") + `<p class="swipe-hint">글을 누르면 바로 고칠 수 있어요. 오른쪽으로 밀면 보내고, 왼쪽으로 밀면 거절해요. 승인 없이는 아무것도 보내지 않아요.</p>`;
  document.querySelectorAll("#decisions textarea").forEach(grow);
}

function grow(t) { t.style.height = "auto"; t.style.height = t.scrollHeight + "px"; }

// 고친 글을 상태에 반영하고, 카드 전체를 다시 그리지 않고 버튼·표시만 바꾼다
function setEdit(id, text) {
  edits.set(id, text);
  const d = S.drafts.find((x) => x.id === id);
  const card = document.querySelector(`.decision[data-draft="${id}"]`);
  if (!d || !card) return;
  card.classList.toggle("edited", isEdited(d));
  card.querySelector("[data-approve]").textContent = isEdited(d) ? "고친 내용으로 보내기" : "승인하고 보내기";
  card.querySelectorAll(".note-chip").forEach((c) => c.classList.toggle("on", text.endsWith(MED_NOTE + c.dataset.v)));
}

function startEdit(id) {
  const d = S.drafts.find((x) => x.id === id);
  if (!d) return;
  edits.set(id, d.content);
  renderDecisions();
  const t = document.querySelector(`[data-edit="${id}"], [data-note="${id}"]`);
  if (t) { t.focus(); t.setSelectionRange(t.value.length, t.value.length); }
}

document.addEventListener("input", (e) => {
  const t = e.target;
  if (t.dataset.edit) { grow(t); setEdit(+t.dataset.edit, t.value); }
  if (t.dataset.note) {
    grow(t);
    const d = S.drafts.find((x) => x.id === +t.dataset.note);
    if (d) setEdit(d.id, d.content.split(MED_NOTE)[0] + MED_NOTE + t.value);
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.dataset && e.target.dataset.note) { e.preventDefault(); e.target.blur(); }
});
// 글쓰기를 마치면 (포커스가 빠지면) 멈춰 있던 새 상태를 그린다
document.addEventListener("focusout", (e) => { if (e.target.matches && e.target.matches("#decisions textarea")) setTimeout(() => S && !busy && renderDecisions(), 0); });

function cellHTML(c, fresh) {
  const body = c.bodyHTML || (c.body ? esc(c.body) : "");
  const list = c.list && c.list.length ? `<ul>${c.list.map((x) => `<li>${c.listHTML ? x : esc(x)}</li>`).join("")}</ul>` : "";
  return `<div class="cell${c.small ? " sent-row" : ""}${c.cls === "conflict" ? " conflict" : ""}${fresh ? " fresh" : ""}" data-key="${esc(c.key)}">
    <span class="ico ${c.ico}">${esc(c.ch)}</span>
    <div class="cell-main"><div class="cell-head"><b>${esc(c.title)}</b><time>${hm(c.ts)}</time></div>
      ${body ? `<p>${body}</p>` : ""}${list}
      ${c.also.length ? `<div class="also">${c.also.join("")}</div>` : ""}
      ${c.quote ? `<div class="quote">${esc(c.quote)}</div>` : ""}
      ${c.chips.map(([k, t]) => `<span class="chip ${k}">${esc(t)}</span>`).join(" ")}</div></div>`;
}

function renderFeed(feed) {
  if (!S.log.length) return;
  const first = seen === null;
  const fresh = first ? [] : feed.filter((c) => !seen.has(c.key));
  seen = new Set(feed.map((c) => c.key));
  const byDay = new Map();
  for (const c of [...feed].reverse()) {
    const d = c.ts.slice(0, 10);
    if (!byDay.has(d)) byDay.set(d, []);
    byDay.get(d).push(c);
  }
  const today = S.clock.slice(0, 10);
  let html = "";
  for (const [d, cs] of [...byDay.entries()].sort((a, b) => b[0].localeCompare(a[0]))) {
    html += `<div class="group-title"><span>${d === today ? "오늘" : dayLong(d)}</span><span>${cs.filter((c) => !c.small).length}건</span></div>
      <div class="group">${cs.map((c) => { try { return cellHTML(c, fresh.includes(c)); } catch (e) { console.error(e); return ""; } }).join("")}</div>`;
  }
  $("#feed").innerHTML = html || `<div class="empty"><strong>아직 알릴 일이 없어요</strong>메시지는 계속 읽고 있어요.</div>`;
  const fa = fresh.filter((c) => !c.small);
  if (fa.length) banner(fa[fa.length - 1], fa.length - 1);
}

function renderToday(today) {
  const rows = S.ledger.filter((r) => r.date === today);
  if (!rows.length) { $("#todayList").innerHTML = `<div class="empty"><strong>오늘 장부가 비어 있어요</strong>메시지가 오면 아이별로 쌓여요.</div>`; return; }
  const TAG = { 예정: ["todo", "할 일"], 완료: ["done", "완료"], 보류: ["hold", "확인 중"], 취소됨: ["off", "취소"], 전송됨: ["todo", "확정"], 확인됨: ["todo", "확정"], 거절됨: ["off", "안 함"], 초안: ["hold", "초안"] };
  const timeOf = (r) => (r.deadline ? hm(r.deadline) : (r.content.match(/(\d{1,2}):(\d\d)/) || [""])[0]);
  const row = (r) => {
    let [k, t] = TAG[r.status] || ["off", r.status];
    if (r.item === "출석" && /결석/.test(r.content)) [k, t] = ["off", "결석"];
    const tm = timeOf(r);
    return `<div class="today-row${r.status === "완료" ? " done" : ""}"><time class="${tm ? "" : "none"}">${tm || "–"}</time>
      <span class="what"><b>${esc(kidName(r.child_id))} ${esc(r.item)}</b><span>${esc(r.content)}</span></span><span class="tag ${k}">${t}</span></div>`;
  };
  const timed = rows.filter(timeOf).sort((a, b) => timeOf(a).padStart(5, "0").localeCompare(timeOf(b).padStart(5, "0")));
  const other = rows.filter((r) => !timeOf(r));
  const allergies = S.children.filter((c) => c.allergies.length);
  $("#todayList").innerHTML =
    (timed.length ? `<div class="group-title"><b>시간 맞춰 할 일</b><span>${timed.length}건</span></div><div class="group">${timed.map(row).join("")}</div>` : "") +
    (other.length ? `<div class="group-title"><b>오늘 바뀐 일</b><span>${other.length}건</span></div><div class="group">${other.map(row).join("")}</div>` : "") +
    (allergies.length ? `<div class="group-title"><b>알레르기 주의</b></div><div class="group"><div class="allergy-line">${allergies.map((c) => `<span>${esc(c.name)} · ${esc(c.allergies.join(", "))}</span>`).join("")}</div></div>` : "");
}

// ── 할 일: 오늘·내일·모레 (장부에서, 재생 시계 기준) ─────────
const checking = new Set();   // 누르고 서버 답을 기다리는 줄 (바로 채워 보이게)
function addDays(d, n) {
  const [y, m, dd] = d.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, dd + n)).toISOString().slice(0, 10);
}
function remTime(r) {
  if (r.deadline) return hm(r.deadline);
  const m = r.content.match(/(\d{1,2}):(\d\d)/);
  return m ? `${m[1].padStart(2, "0")}:${m[2]}` : "";
}
// 선생님이 고친 줄에 다른 말이 들어옴 (고친 뒤의 것만): 할 일 목록에 표시하고, 세부사항에서 무슨 말인지 보여 준다
function conflictFor(r) {
  let hit = null;   // 시각이 아니라 기록 순서로 본다: 고친 것과 새 메시지가 같은 시각일 수 있다
  for (const l of S.log) for (const o of l.outcomes) {
    if (o.ledger_id !== r.id) continue;
    if (o.reason_code === "teacher_edit_conflict") hit = { o, l };
    else if (o.action === "record") hit = null;   // 선생님이 다시 고치거나 체크함
  }
  return hit;
}
function remRow(r, day, today) {
  const [cls] = ITEM_ICO[r.item] || ["cls"];
  const absent = r.item === "출석" && /결석/.test(r.content);
  const cancel = ["취소됨", "거절됨"].includes(r.status) || absent;
  const done = r.status === "완료" || checking.has(r.id);
  const future = day > today;
  const tm = remTime(r);
  const late = !done && !cancel && day === today && tm && tm < hm(S.clock);
  const kidAllergy = (S.children.find((c) => c.id === r.child_id) || {}).allergies || [];
  const title = r.child_id === "_class" ? `<b>${esc(r.key && r.key !== "default" && !r.key.startsWith("manual") ? r.key : "반 전체 " + r.item)}</b>` : `<b>${esc(kidName(r.child_id))} ${esc(r.item)}</b>`;
  let flag = "";
  const clash = conflictFor(r);
  if (clash) flag = `<span class="flag allergy">말이 엇갈려요</span>`;
  else if (absent) flag = `<span class="flag">결석</span>`;
  else if (r.needs_form) flag = `<span class="flag hold">의뢰서 필요</span>`;
  else if (r.status === "보류") flag = `<span class="flag hold">확인 중</span>`;
  else if (r.status === "취소됨") flag = `<span class="flag">취소</span>`;
  else if (r.item === "대체식" && kidAllergy.length) flag = `<span class="flag allergy">${esc(kidAllergy.join("·"))} 알레르기</span>`;
  const circle = cancel ? `<span class="circle off" aria-hidden="true"></span>`
    : `<button class="circle${done ? " on" : ""}${future && !done ? " future" : ""}" data-check="${r.id}" data-day="${day}"${done ? ` data-done="1"` : ""}
         aria-label="${esc(kidName(r.child_id))} ${esc(r.item)} ${done ? "완료됨, 누르면 체크 해제" : r.needs_form ? "서명된 의뢰서 확인하기" : "완료로 체크"}"></button>`;
  return `<div class="rem ${cls}${done ? " done" : ""}${cancel ? " cancel" : ""}" data-lid="${r.id}">${circle}
    <button class="rem-main" data-row="${r.id}" aria-label="${esc(kidName(r.child_id))} ${esc(r.item)} 고치기"><div class="rem-title">${title}${flag}${r.source === "teacher" ? `<span class="flag mine">직접 고침</span>` : ""}</div><div class="rem-sub">${esc(r.content)}</div></button>
    ${tm ? `<time class="${late ? "late" : ""}">${tm}</time>` : "<span></span>"}</div>`;
}
function renderDays(today) {
  const LABEL = ["오늘", "내일", "모레"];
  let open = 0;
  $("#daysSub").textContent = `${dayLong(today)} · ${hm(S.clock)} 기준`;
  $("#daysList").innerHTML = LABEL.map((label, i) => {
    const day = addDays(today, i);
    const rows = S.ledger.filter((r) => r.date === day)
      .sort((a, b) => (remTime(a) || "99").localeCompare(remTime(b) || "99") || a.id - b.id);
    const left = rows.filter((r) => !["완료", "취소됨", "거절됨"].includes(r.status) && !(r.item === "출석" && /결석/.test(r.content)) && !checking.has(r.id)).length;
    if (i === 0) open = left;
    const [, m, d] = day.split("-").map(Number);
    return `<section class="day" aria-label="${label}">
      <div class="day-head"><h2>${label}</h2><span>${m}월 ${d}일 ${DAYS[new Date(Date.UTC(+day.slice(0, 4), m - 1, d)).getUTCDay()]}${rows.length ? ` · 남은 일 <b>${left}</b>` : ""}</span></div>
      ${rows.length ? rows.map((r) => remRow(r, day, today)).join("")
        : `<div class="rem empty-row"><span class="circle blank"></span><div class="rem-main"><div class="rem-title">아직 할 일이 없어요</div></div><span></span></div>`}
      <button class="rem-add" data-add="${day}"><span class="plus" aria-hidden="true"></span>새로운 할 일</button>
    </section>`;
  }).join("") + `<p class="days-foot">동그라미를 누르면 장부에 ‘완료’로 기록되고, 다시 누르면 체크가 풀려요. 줄을 누르면 직접 고칠 수 있고, 선생님이 고친 내용은 Margin이 덮어쓰지 않아요. 투약을 체크하면 투약보고서 초안이 만들어지고, 승인해야 보내져요. ‘의뢰서 필요’인 약은 서명된 의뢰서를 확인해야 체크할 수 있어요. 내일·모레 일은 그날 체크할 수 있어요.</p>`;
  const b = $("#daysBadge");
  b.hidden = !open; b.textContent = open;
}

async function check(btn, confirmed = false) {
  const id = +btn.dataset.check;
  if (btn.dataset.done) return uncheck(btn, id);
  const held = S.ledger.find((x) => x.id === id);
  if (held && held.needs_form) return medFormSheet(held);   // 보류된 약: 의뢰서 확인이 먼저, 체크는 그다음
  if (btn.dataset.day > S.clock.slice(0, 10)) { hud("그날이 되면 체크할 수 있어요", "no"); return; }
  if (held && held.ask && held.ask.done && !confirmed)
    return askSheet("예정보다 일러요", held.ask.done, "네, 먹였어요", () => check(document.querySelector(`[data-check="${id}"]`) || btn, true));
  checking.add(id);
  btn.classList.add("on", "pop");
  btn.closest(".rem").classList.add("done");
  if (navigator.vibrate) navigator.vibrate(10);
  const r = await act("/api/check", { ledger_id: id, confirmed });
  checking.delete(id);
  render();
  if (!r) return;
  const row = S.ledger.find((x) => x.id === id);
  if (row && row.status === "완료") undoToast(row.item === "투약" ? "완료 · 투약보고서 초안을 만들었어요" : "완료로 기록했어요", r);
}

// ── 보류된 약: 1) 서명된 의뢰서 확인 → 할 일로 2) 먹인 뒤 동그라미 체크 ──
function medFormSheet(r) {
  const h = r.needs_form;
  openSheet(`<div class="sheet-head"><button class="nav-btn" data-close>취소</button><h2>의뢰서 확인</h2><span></span></div>
    <div class="sheet-body edit-sheet">
      <p class="lead"><b>서명된 의뢰서를 받았나요?</b><br>${esc(kidName(r.child_id))} · ${esc(r.content)}</p>
      <div class="group form">
        <label class="form-row"><span>약 이름</span><input type="text" id="mName" maxlength="40" value="${esc(h.medicine)}" placeholder="예: 해열시럽"></label>
        <label class="form-row"><span>용량</span><input type="text" id="mDose" maxlength="40" value="${esc(h.dose)}" placeholder="예: 5ml"></label>
        <label class="form-row"><span>시각</span><input type="time" id="mTime" value="${esc(h.time)}"></label>
        <div class="form-row col"><span>보관</span>${seg("storage", [["실온", "실온"], ["냉장", "냉장"]], h.storage)}</div>
      </div>
      <p class="form-note">의뢰서에 적힌 그대로인지 봐 주세요. 이 내용으로 투약보고서를 만들어요. 확인하면 할 일로 옮겨지고, 약을 먹인 뒤에 동그라미를 눌러 주세요.</p>
      <button class="confirm" data-med-form="${r.id}">의뢰서 받음 (서명 확인)</button>
    </div>`);
}
async function confirmMedForm(id) {
  const body = { ledger_id: id, medicine: $("#mName").value.trim(), dose: $("#mDose").value.trim(), time: $("#mTime").value,
    storage: (document.querySelector('[data-seg="storage"] [aria-checked="true"]') || {}).dataset?.segv || "" };
  const empty = [["medicine", "약 이름"], ["dose", "용량"], ["time", "시각"], ["storage", "보관"]].filter(([k]) => !body[k]).map(([, t]) => t);
  if (empty.length) { hud(`의뢰서를 보고 · ${empty.join(", ")}도 적어 주세요`, "no"); return; }
  closeSheet();
  await afterEdit(await act("/api/med_form", body), "의뢰서 확인 · 할 일로 옮겼어요");
}

// ── 되돌리기 (실행 취소) ─────────────────────────────
// 체크된 동그라미를 다시 누르면 체크 해제. 체크·수정·삭제·승인·거절 뒤에는 몇 초 동안 아래에 '실행 취소'.
async function uncheck(btn, id) {
  checking.add(id);
  btn.classList.remove("on");
  btn.closest(".rem").classList.remove("done");
  if (navigator.vibrate) navigator.vibrate(8);
  const r = await act("/api/undo", { ledger_id: id });
  checking.delete(id);
  render();
  afterUndo(r);
}

function undoToast(text, r) {
  const ev = r && S.log[r.from_seq] && S.log[r.from_seq].event;
  const t = $("#toast");
  t.innerHTML = `<span>${esc(text)}</span>${ev ? `<button data-undo="${esc(ev.id)}">실행 취소</button>` : ""}`;
  t.hidden = false;
  requestAnimationFrame(() => t.classList.add("show"));
  clearTimeout(undoToast.t);
  undoToast.t = setTimeout(hideToast, 5000);
}
function hideToast() {
  const t = $("#toast");
  t.classList.remove("show");
  clearTimeout(undoToast.t);
  setTimeout(() => { if (!t.classList.contains("show")) t.hidden = true; }, 250);
}

async function undoEvent(id) {
  hideToast();
  afterUndo(await act("/api/undo", { event_id: id }));
}

function afterUndo(r) {
  if (!r) return;
  const outs = S.log.slice(r.from_seq ?? S.log.length).flatMap((l) => l.outcomes);
  const blocked = outs.find((o) => o.reason_code === "undo_blocked");
  if (blocked) return hud("그 뒤로 또 바뀐 일이라 되돌리지 않았어요", "no");
  if (outs.some((o) => o.reason_code === "undo_after_sent")) {
    switchTab("alerts");
    return hud("이미 보낸 건 되돌릴 수 없어요 · 정정 안내 초안을 만들었어요", "no");
  }
  const u = outs.find((o) => o.reason_code === "teacher_undo");
  const d = (u && u.details) || {};
  hud(d.withdrawn && d.withdrawn.length ? "되돌렸어요 · 보고서 초안도 거뒀어요"
    : d.reopened && d.reopened.length ? "되돌렸어요 · 다시 승인 대기예요" : "되돌렸어요");
}

// ── 할 일 직접 고치기 (선생님 수동 수정) ─────────────────
const EDIT_STATUS = [["예정", "예정"], ["확인됨", "확정"], ["보류", "확인 중"], ["완료", "완료"], ["취소됨", "취소"]];
function seg(name, opts, cur) {
  return `<div class="seg" role="radiogroup" data-seg="${name}">${opts.map(([v, t]) =>
    `<button type="button" role="radio" data-segv="${esc(v)}" aria-checked="${v === cur}">${esc(t)}</button>`).join("")}</div>`;
}
function rowSheet(id, day) {
  const r = id ? S.ledger.find((x) => x.id === id) : null;
  const today = S.clock.slice(0, 10);
  const date = r ? r.date : day;
  const statuses = r && !EDIT_STATUS.some(([v]) => v === r.status) ? [[r.status, r.status], ...EDIT_STATUS] : EDIT_STATUS;
  const time = r ? (r.deadline ? hm(r.deadline) : "") : "";
  const src = r && r.evidence_event_id ? S.log.find((l) => l.event.id === r.evidence_event_id) : null;
  const clash = r && conflictFor(r);
  const origin = r ? (clash ? `<b>말이 엇갈려요.</b> ${esc(clash.l.sender_name || "")} ${hm(clash.o.ts)}: “${esc(clash.o.details.quote || clash.l.text || "")}” → ${esc(clash.o.details.proposed)}. 맞으면 내용을 고쳐 주세요.`
    : r.source === "teacher" ? "선생님이 직접 고친 줄이에요. Margin은 이 줄을 덮어쓰지 않고, 다른 말이 오면 선생님께 물어봐요."
    : src && isMsg(src) ? `${esc(src.sender_name || src.event.sender)} ${hm(src.event.ts)}: “${esc((r.evidence_quote || src.text).slice(0, 80))}”` : "") : "";
  const [, m, d] = date.split("-").map(Number);
  const dayLabel = ["오늘", "내일", "모레"][Math.round((Date.parse(date) - Date.parse(today)) / 864e5)] || `${m}/${d}`;
  openSheet(`<div class="sheet-head"><button class="nav-btn" data-close>취소</button><h2>${r ? "세부사항" : "새로운 할 일"}</h2><button class="nav-btn right" data-save-row="${r ? r.id : ""}" data-date="${date}">${r ? "완료" : "추가"}</button></div>
    <div class="sheet-body edit-sheet">
      <div class="group form">
        ${r ? `<div class="form-row"><span>아이</span><b>${esc(kidName(r.child_id))}</b></div>
               <div class="form-row"><span>항목</span><b>${esc(r.item)}</b></div>`
            : `<label class="form-row"><span>아이</span><select id="fChild"><option value="">고르기</option><option value="_class">반 전체</option>${S.children.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("")}</select></label>
               <label class="form-row"><span>항목</span><select id="fItem">${S.items.map((it) => `<option${it === "일반업무" ? " selected" : ""}>${esc(it)}</option>`).join("")}</select></label>`}
        <div class="form-row"><span>날짜</span><b>${dayLabel} · ${m}월 ${d}일</b></div>
      </div>
      <div class="group form"><textarea id="fContent" rows="2" placeholder="예: 할머니 인계, 해열시럽 5ml (실온)">${esc(r ? r.content : "")}</textarea></div>
      <div class="group form">
        <label class="form-row"><span>시각</span><input type="time" id="fTime" value="${time}"></label>
        <div class="form-row col"><span>상태</span>${seg("status", statuses, r ? r.status : "예정")}</div>
      </div>
      ${(r ? r.item : "") === "투약" || !r ? `<p class="form-note" id="medNote"${r ? "" : " hidden"}>투약은 서명된 투약의뢰서가 있어야 확정돼요. 약·용량·시각을 바꾸면 의뢰서와 달라져서 ‘확인 중’으로 남아요.</p>` : ""}
      ${origin ? `<p class="form-note origin">${origin}</p>` : ""}
      ${r ? `<button class="danger" data-delete-row="${r.id}">이 할 일 삭제</button>` : ""}
    </div>`);
  const ta = $("#fContent"); grow(ta);
  if (!r) $("#fItem").addEventListener("change", (e) => { $("#medNote").hidden = e.target.value !== "투약"; });
}

async function saveRow(btn) {
  const id = btn.dataset.saveRow ? +btn.dataset.saveRow : null;
  const status = (document.querySelector('[data-seg="status"] [aria-checked="true"]') || {}).dataset?.segv;
  const body = { op: id ? "update" : "add", content: $("#fContent").value.trim(), time: $("#fTime").value, status };
  if (id) body.ledger_id = id;
  else {
    body.child = $("#fChild").value; body.item = $("#fItem").value; body.date = btn.dataset.date;
    if (!body.child) { hud("아이를 골라 주세요", "no"); return; }
  }
  if (!body.content) { hud("내용을 적어 주세요", "no"); return; }
  const send = async () => afterEdit(await act("/api/edit", body), id ? "고쳤어요" : "추가했어요");
  const ask = ((S.ledger.find((x) => x.id === id) || {}).ask || {})[{ 완료: "done", 취소됨: "delete" }[status]];
  if (ask) return askSheet(status === "완료" ? "예정보다 일러요" : "취소할까요?", ask, status === "완료" ? "네, 먹였어요" : "그래도 취소하기", () => { body.confirmed = true; return send(); }, status !== "완료");
  closeSheet();
  await send();
}
function deleteRow(id) {
  const send = async (confirmed) => afterEdit(await act("/api/edit", { op: "delete", ledger_id: id, confirmed }), "삭제했어요");
  const ask = ((S.ledger.find((x) => x.id === id) || {}).ask || {}).delete;
  if (ask) return askSheet("삭제할까요?", ask, "그래도 삭제하기", () => send(true), true);
  closeSheet();
  return send(false);
}

// ── 하기 전에 한 번 더 묻기 ───────────────────────────
let onYes = null;
function askSheet(title, text, yes, fn, danger = false) {
  onYes = fn;
  openSheet(`<div class="sheet-head"><button class="nav-btn" data-close>취소</button><h2>${esc(title)}</h2><span></span></div>
    <div class="sheet-body"><p class="lead">${esc(text)}</p><button class="${danger ? "danger" : "confirm"}" data-yes>${esc(yes)}</button></div>`);
}

async function afterEdit(r, okText) {
  if (!r) return;
  const outs = S.log.slice(r.from_seq ?? S.log.length).flatMap((l) => l.outcomes);
  const held = outs.find((o) => o.action === "pending");
  if (held) hud(held.reason.split(":")[0].replace(/ →.*$/, ""), "no");
  else undoToast(okText, r);
}

// ── 배너·HUD·시트 ───────────────────────────────────
function banner(c, more) {
  const b = $("#banner");
  const text = c.body || (c.bodyHTML ? c.bodyHTML.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ") : "") || (c.list ? c.list.join(" / ").replace(/<[^>]+>/g, "") : "");
  b.innerHTML = `<img src="/icons/icon-192.png" alt="">
    <div><div class="b-head"><b>Margin</b><span>지금</span></div>
    <p><b>${esc(c.title)}</b> ${esc(text)}</p>${more > 0 ? `<small>외 ${more}개</small>` : ""}</div>`;
  b.dataset.key = c.key;
  b.classList.add("show");
  if (navigator.vibrate) navigator.vibrate(12);
  clearTimeout(banner.t);
  banner.t = setTimeout(() => b.classList.remove("show"), 4600);
}

function hud(text, kind = "ok") {
  const h = $("#hud");
  const icon = kind === "ok" ? '<path d="M14 29l10 10 19-21"/>' : '<path d="M18 18l20 20M38 18 18 38"/>';
  h.className = `hud ${kind}${text.length > 14 ? " wide" : ""}`;
  h.innerHTML = `<svg viewBox="0 0 56 56">${icon}</svg><span>${esc(text).replace(" · ", "<br>")}</span>`;
  h.hidden = false;
  clearTimeout(hud.t);
  hud.t = setTimeout(() => (h.hidden = true), kind === "ok" ? 1300 : 2600);
}

function openSheet(html) {
  const sh = $("#sheet"), bd = $("#backdrop");
  sh.innerHTML = `<div class="grabber"></div>${html}`;
  sh.hidden = false; bd.hidden = false;
  requestAnimationFrame(() => { sh.classList.add("show"); bd.classList.add("show"); });
}
function closeSheet() {
  const sh = $("#sheet"), bd = $("#backdrop");
  sh.classList.remove("show"); bd.classList.remove("show");
  setTimeout(() => { sh.hidden = true; bd.hidden = true; }, 350);
}

const REASONS = ["제가 직접 보낼게요", "내용을 고쳐서 보낼게요", "이제 필요 없어요", "보호자와 통화했어요"];
function rejectSheet(id) {
  const d = S.drafts.find((x) => x.id === id);
  openSheet(`<div class="sheet-head"><button class="nav-btn" data-close>취소</button><h2>보내지 않을까요?</h2><span></span></div>
    <div class="sheet-body"><p class="lead">${esc(d.recipient)}에게 보낼 ${esc(KIND[d.kind] || d.kind)}를 보내지 않아요. 같은 건은 다시 묻지 않아요.</p>
    <div class="group reasons" role="radiogroup">${REASONS.map((r, i) => `<button class="reason" role="radio" aria-checked="${i === 0}" data-reason="${esc(r)}"><span>${esc(r)}</span><i class="check"></i></button>`).join("")}</div>
    <input class="reason-input" id="reasonText" placeholder="직접 적기 (선택)" aria-label="거절 사유 직접 적기">
    <button class="danger" data-confirm-reject="${id}">거절하기</button></div>`);
}

function quietSheet() {
  const today = S.clock.slice(0, 10);
  const items = S.log.filter((l) => l.event.ts.startsWith(today) && isMsg(l) && l.outcomes.every((o) => o.action === "silence" || o.action === "baseline")).reverse();
  openSheet(`<div class="sheet-head"><span></span><h2>조용히 넘긴 메시지</h2><button class="nav-btn right" data-close>완료</button></div>
    <div class="sheet-body"><p class="lead">선생님께 알리지 않은 메시지와 그 이유예요.</p>
    <div class="group">${items.map((l) => `<div class="quiet-item"><div class="q-head"><b>${esc(l.sender_name || l.event.sender)}</b><span>${hm(l.event.ts)} · ${esc(l.channel || "")}</span></div>
      <p>${esc(l.text)}</p><div class="q-why">${esc(l.outcomes.map((o) => o.reason).join(" · "))}</div></div>`).join("") || '<div class="quiet-item">아직 없어요</div>'}</div></div>`);
}

function demoSheet() {
  const opt = (k, t, s) => `<button class="reason" data-demo="${k}"><span>${t}${s ? `<br><small>${s}</small>` : ""}</span></button>`;
  openSheet(`<div class="sheet-head"><span></span><h2>데모 재생</h2><button class="nav-btn right" data-close>완료</button></div>
    <div class="sheet-body"><p class="lead">합성 데이터로 사흘을 재생해요. 공책 화면(${location.host})과 같은 장부를 봐요.</p>
    <div class="group demo-list">${opt("one", "다음 메시지")}${opt("alert", "다음 알림까지")}${opt("day", "이 날 끝까지")}${opt("reset", "처음부터", "장부를 비우고 다시 시작해요")}</div>
    <div class="group-title"><span>다른 화면</span></div>
    <div class="group demo-list"><button class="reason" data-href="/"><span>Margin의 공책 (에이전트의 판단 과정)</span></button><button class="reason" data-href="/split"><span>나란히 보기 (영상용)</span></button></div></div>`);
}

// ── 입력 ───────────────────────────────────────────
document.addEventListener("click", async (e) => {
  const t = e.target.closest("button, [data-open], #banner, #backdrop");
  if (t && t.matches("[data-open]") && Date.now() - lastSwipe < 400) return;
  if (!t) return;
  if (t.id === "backdrop" || t.dataset.close !== undefined) return closeSheet();
  if (t.dataset.tab) return switchTab(t.dataset.tab);
  if (t.id === "demoBtn") return demoSheet();
  if (t.id === "quietBtn") return quietSheet();
  if (t.id === "banner") {
    t.classList.remove("show"); switchTab("alerts");
    const cell = document.querySelector(`.cell[data-key="${CSS.escape(t.dataset.key || "")}"]`);
    if (cell) cell.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  if (t.dataset.open) return startEdit(+t.dataset.open);
  if (t.dataset.chip) {
    const d = S.drafts.find((x) => x.id === +t.dataset.chip);
    if (!d) return;
    const ta = document.querySelector(`[data-note="${d.id}"]`);
    if (ta) { ta.value = t.dataset.v; grow(ta); }
    return setEdit(d.id, d.content.split(MED_NOTE)[0] + MED_NOTE + t.dataset.v);
  }
  if (t.dataset.revert) { edits.delete(+t.dataset.revert); document.activeElement.blur(); return renderDecisions(); }
  if (t.dataset.check) return check(t);
  if (t.dataset.undo) return undoEvent(t.dataset.undo);
  if (t.dataset.row) return rowSheet(+t.dataset.row);
  if (t.dataset.add) return rowSheet(null, t.dataset.add);
  if (t.dataset.segv !== undefined) {
    t.parentElement.querySelectorAll("button").forEach((b) => b.setAttribute("aria-checked", b === t ? "true" : "false"));
    return;
  }
  if (t.dataset.saveRow !== undefined) return saveRow(t);
  if (t.dataset.medForm) return confirmMedForm(+t.dataset.medForm);
  if (t.dataset.deleteRow) return deleteRow(+t.dataset.deleteRow);
  if (t.dataset.yes !== undefined) { const fn = onYes; onYes = null; closeSheet(); return fn && fn(); }
  if (t.dataset.approve) return approve(+t.dataset.approve);
  if (t.dataset.reject) return rejectSheet(+t.dataset.reject);
  if (t.dataset.reason) {
    t.closest(".reasons").querySelectorAll(".reason").forEach((r) => r.setAttribute("aria-checked", r === t ? "true" : "false"));
    return;
  }
  if (t.dataset.confirmReject) {
    const typed = $("#reasonText").value.trim();
    const picked = document.querySelector('.reason[aria-checked="true"]');
    closeSheet();
    const r = await act("/api/decide", { draft_id: +t.dataset.confirmReject, decision: "reject", reason: typed || (picked && picked.dataset.reason) || null });
    if (r) undoToast("보내지 않을게요", r);
    return;
  }
  if (t.dataset.demo) {
    closeSheet();
    if (t.dataset.demo === "reset") { seen = null; return act("/api/reset", {}); }
    return act("/api/step", { mode: t.dataset.demo });
  }
  if (t.dataset.href) { location.href = t.dataset.href; }
});

async function approve(id) {
  const d = S.drafts.find((x) => x.id === id);
  const edited = d && isEdited(d);
  const body = { draft_id: id, decision: "approve" };
  if (edited) body.content = edits.get(id);
  if (document.activeElement) document.activeElement.blur();
  const r = await act("/api/decide", body);
  if (!r) return;
  const still = S.drafts.find((x) => x.id === id && x.status === "초안");
  if (still) {
    // 고친 글이 검사에 걸리면 보내지 않고 카드에 그대로 남는다
    const blocked = [...S.log].reverse().flatMap((l) => l.outcomes).find((o) => o.reason_code === "teacher_edit_blocked" && o.details && o.details.draft_id === id);
    const card = document.querySelector(`.decision[data-draft="${id}"]`);
    if (card) card.style.transform = "";
    document.querySelector(`[data-wrap="${id}"]`)?.classList.remove("go-yes", "go-no");
    hud(blocked ? blocked.reason.replace(/^고친 문장을 보낼 수 없어요: /, "") : "보내지 못했어요", "no");
    return;
  }
  edits.delete(id);
  undoToast(edited ? "고쳐서 보냈어요" : "보냈어요", r);
}

function switchTab(name) {
  document.querySelectorAll(".tabbtn").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === name ? "true" : "false"));
  for (const t of ["alerts", "today", "days"]) $(`#tab-${t}`).hidden = name !== t;
  $("#navTitle").textContent = { alerts: "알림", today: "오늘", days: "할 일" }[name];
  $("#scroller").scrollTop = 0;
}

// 큰 제목이 올라가면 내비게이션 바에 작은 제목 (휴대폰 기본 앱처럼)
$("#scroller").addEventListener("scroll", (e) => $("#nav").classList.toggle("solid", e.target.scrollTop > 34), { passive: true });

// 결정 카드 밀기: 오른쪽 = 보내기, 왼쪽 = 거절
let drag = null;
let lastSwipe = 0;
document.addEventListener("pointerdown", (e) => {
  const card = e.target.closest(".decision");
  if (!card || e.target.closest("button, textarea, .note-field") || busy) return;
  drag = { card, wrap: card.parentElement, x: e.clientX, y: e.clientY, dx: 0, on: false, crossed: false };
});
document.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
  if (!drag.on) {
    if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) { drag = null; return; }
    if (Math.abs(dx) < 8) return;
    drag.on = true; drag.card.classList.add("dragging"); drag.card.setPointerCapture?.(e.pointerId);
  }
  drag.dx = dx;
  const damp = Math.sign(dx) * Math.min(Math.abs(dx), 140 + Math.max(0, Math.abs(dx) - 140) * 0.3);
  drag.card.style.transform = `translateX(${damp}px)`;
  drag.wrap.classList.toggle("go-yes", dx > 20);
  drag.wrap.classList.toggle("go-no", dx < -20);
  const over = Math.abs(dx) > 110;
  if (over !== drag.crossed) { drag.crossed = over; if (over && navigator.vibrate) navigator.vibrate(8); }
});
function endDrag() {
  if (!drag) return;
  const { card, wrap, dx, on } = drag;
  drag = null;
  card.classList.remove("dragging");
  if (!on) return;
  lastSwipe = Date.now();
  const id = +card.dataset.draft;
  if (dx > 110) { card.style.transform = "translateX(110%)"; approve(id); return; }
  card.style.transform = "";
  setTimeout(() => wrap.classList.remove("go-yes", "go-no"), 300);
  if (dx < -110) rejectSheet(id);
}
document.addEventListener("pointerup", endDrag);
document.addEventListener("pointercancel", endDrag);

if ("serviceWorker" in navigator && (location.protocol === "https:" || location.hostname === "localhost" || location.hostname === "127.0.0.1")) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

api("/api/state").then((s) => { S = s; render(); poll(); }).catch((e) => hud(e.message, "no"));
