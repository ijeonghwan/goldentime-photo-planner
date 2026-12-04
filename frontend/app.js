/* 골든타임 프론트엔드 (Vue 3, 빌드 없음). API: /api/chat/stream, /api/plans, /api/logs */
const { createApp, ref, reactive, computed, nextTick, onMounted } = Vue;

const TABS = [{ id: 'chat', label: '대화' }, { id: 'plans', label: '계획' }, { id: 'logs', label: '로그' }];
const NODES = [
  { id: 'analyze', label: '분석', sub: 'LLM' },
  { id: 'plan', label: '계획', sub: '코드' },
  { id: 'execute', label: '실행', sub: 'Tool' },
  { id: 'judge', label: '판단', sub: '코드' },
  { id: 'respond', label: '응답', sub: 'LLM' },
];
const NODE_LABEL = Object.fromEntries(NODES.map(n => [n.id, n.label]));
const TOOL_LABEL = {
  resolve_date: '날짜 해석', geocode_place: '장소 좌표', search_spots: '후보지 검색',
  get_sun_moon_times: '해·달 시각', get_moon_phase: '월령', get_sky_forecast: '날씨 예보', get_travel_time: '이동시간',
  search_photo_guide: '가이드 검색', add_to_calendar: '캘린더 등록', get_air_quality: '미세먼지', get_tide_extremes: '물때', list_calendar_events: '일정 조회',
};
const AXIS = { time: '시간대', place: '장소', date: '날짜' };
const MODE = { milkyway: '은하수·별', sunset: '일몰', sunrise: '일출', sea_parting: '바다갈라짐' };
const STATUS = {
  completed: '완료', completed_with_failures: '일부 실패', needs_input: '되물음', unsupported: '미지원',
  error: '오류', failed: '실패', incomplete: '미완료',
};
const SEVERITY = { critical: '심각', warning: '주의', info: '참고' };
const SEV_RANK = { critical: 3, warning: 2, info: 1 };
function topSeverity(list) { return (list || []).reduce((top, a) => (SEV_RANK[a.severity] > SEV_RANK[top] ? a.severity : top), 'info'); }
const ISSUE = {
  MOON: '달빛', CLOUDY: '날씨', NO_FORECAST: '예보 없음', TOO_FAR: '거리', TOO_LATE: '도착 불가', WARNING: '특보',
  PREFERRED_TIME: '시간대', DATA_MISSING: '자료 없음', NO_WINDOW: '구간 없음', HAZE: '미세먼지', TIDE: '물때', BUSY: '기존 일정', NO_ROUTE: '경로 없음',
};
const EXAMPLES = [
  '이번 주말 서울시청에서 출발해서 은하수 찍고 싶어. 3시간 이내로',
  '내일 저녁 서울역에서 일몰 보러 갈만한 곳',
  '오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발',
  '내일 새벽 강남역에서 일출 찍을 곳',
];
const WEEKDAY = '일월화수목금토';

const pad = n => String(n).padStart(2, '0');
const toDate = s => (s ? new Date(s) : null);
function fmtMs(ms) { return ms == null ? '' : ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`; }
function fmtDate(d) { const x = new Date(d + 'T00:00'); return `${x.getMonth() + 1}/${x.getDate()}(${WEEKDAY[x.getDay()]})`; }
function fmtDateTime(s) { const x = toDate(s); return `${x.getMonth() + 1}/${x.getDate()} ${pad(x.getHours())}:${pad(x.getMinutes())}`; }
function fmtTs(s, sec) {
  if (!s) return '';
  const x = toDate(s);
  return sec ? `${pad(x.getHours())}:${pad(x.getMinutes())}:${pad(x.getSeconds())}.${String(x.getMilliseconds()).padStart(3, '0')}`
    : `${x.getMonth() + 1}/${x.getDate()} ${pad(x.getHours())}:${pad(x.getMinutes())}`;
}
function shortStep(id) { return id ? id.replace(/^(sun|sky|travel):/, '').replace(/user-\d+/, '지정 장소') : ''; }
function toLocalInput(iso) { return iso ? iso.slice(0, 16) : ''; }
function md(text) { return DOMPurify.sanitize(marked.parse(text || '', { breaks: true })); }

async function api(path, options = {}) {
  const res = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...options });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body?.error?.message || `요청 실패 (${res.status})`);
  return body;
}

function storage(key, value) {
  try { if (value === undefined) return localStorage.getItem(key); if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); }
  catch { return null; }
}

/* 밤 시간 막대: 천문박명·달·골든아워·촬영 가능 구간을 한 줄에 */
const NightBar = {
  template: '#night-bar',
  props: ['ev'],
  computed: {
    bar() {
      const f = this.ev.facts || {};
      const parts = [];
      if (f.dark_night?.start) parts.push({ s: f.dark_night.start, e: f.dark_night.end, cls: 'dark', label: '천문박명 사이' });
      for (const m of f.moon_up || []) parts.push({ s: m.start, e: m.end, cls: 'moon', label: '달 떠 있음' });
      if (f.golden_hour) parts.push({ s: f.golden_hour.start, e: f.golden_hour.end, cls: 'golden', label: '골든아워' });
      if (f.daylight) parts.push({ s: f.daylight.start, e: f.daylight.end, cls: 'day', label: '낮' });
      for (const w of f.low_tide_windows || []) parts.push({ s: w.start, e: w.end, cls: 'tide', label: '간조 ±1시간' });
      for (const b of (f.calendar && f.calendar.busy) || []) parts.push({ s: b.start, e: b.end, cls: 'busy', label: '기존 일정' });
      if (this.ev.window) parts.push({ s: this.ev.window.start, e: this.ev.window.end, cls: 'window', label: '촬영 가능' });
      if (!parts.length) return null;
      const t0 = Math.min(...parts.map(p => +toDate(p.s))) - 30 * 60e3;
      const t1 = Math.max(...parts.map(p => +toDate(p.e))) + 30 * 60e3;
      const pos = t => ((t - t0) / (t1 - t0)) * 100;
      const segs = parts.map(p => ({ cls: p.cls, left: pos(+toDate(p.s)), width: pos(+toDate(p.e)) - pos(+toDate(p.s)),
        title: `${p.label} ${fmtDateTime(p.s)}~${fmtDateTime(p.e)}` }));
      const ticks = [];
      const step = (t1 - t0) > 8 * 3600e3 ? 2 : 1;
      const first = new Date(t0); first.setMinutes(0, 0, 0); first.setHours(first.getHours() + 1);
      for (let t = +first; t < t1; t += 3600e3) {
        const h = new Date(t).getHours();
        if (h % step === 0) ticks.push({ label: `${pad(h)}시`, left: pos(t) });
      }
      const legend = [...new Map(parts.map(p => [p.cls, { cls: p.cls, label: p.label }])).values()];
      return { segs, ticks, legend };
    },
  },
};

/* 출발지 → 추천 촬영지 지도 (Leaflet + OpenStreetMap, 키 불필요). 다른 후보는 회색 점 */
const SpotMap = {
  template: '#spot-map',
  props: ['origin', 'spot', 'alts'],
  mounted() {
    if (!window.L) return;  // CDN 이 막혀도 나머지 화면은 그대로
    const map = L.map(this.$refs.el, { scrollWheelZoom: false, attributionControl: true });
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 18, attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);
    const o = [this.origin.lat, this.origin.lon], s = [this.spot.lat, this.spot.lon];
    const dot = (ll, color, r, label) => L.circleMarker(ll, { radius: r, color, fillColor: color, fillOpacity: 0.9, weight: 2 })
      .bindTooltip(label).addTo(map);
    L.polyline([o, s], { color: '#f5b94a', weight: 2, dashArray: '6 6', opacity: 0.8 }).addTo(map);
    const pts = [o, s];
    for (const a of this.alts) {
      if (a.spot.name === this.spot.name) continue;
      dot([a.spot.lat, a.spot.lon], '#8f9bc2', 5, `${a.spot.name} · ${a.display.verdict}`);
      pts.push([a.spot.lat, a.spot.lon]);
    }
    dot(o, '#7aa2ff', 7, `출발: ${this.origin.name}`);
    dot(s, '#f5b94a', 9, `추천: ${this.spot.name}`).openTooltip();
    map.fitBounds(pts, { padding: [28, 28] });
    this.map = map;
  },
  beforeUnmount() { if (this.map) this.map.remove(); },
};

const ResultCard = {
  template: '#result-card',
  props: ['ev', 'title', 'suggestion', 'saved', 'compact', 'origin', 'alts', 'checklist'],
  emits: ['save'],
  components: { NightBar, SpotMap },
  setup() { return { ISSUE, fmtDateTime }; },
};

createApp({
  components: { ResultCard },
  setup() {
    const tab = ref('chat');
    const sessionId = ref(storage('gt_session') || '');
    const messages = ref([]);
    const input = ref('');
    const busy = ref(false);
    const streaming = ref('');  // 응답 LLM 이 흘려보내는 중인 답 (answer_delta)
    const messagesEl = ref(null);
    const toasts = ref([]);
    const run = reactive({ nodes: {}, tools: [], replans: [], llm: 0, elapsed: null });
    const plans = ref([]);
    const planForm = ref(null);
    const planError = ref('');
    const logs = ref({ total: 0, items: [] });
    const logDetail = ref(null);
    const logFilterSession = ref(false);
    const logFilterAnomalous = ref(false);

    function toast(text, kind = 'info', ms = 4000) {
      const id = Math.random();
      toasts.value.push({ id, text, kind });
      setTimeout(() => { toasts.value = toasts.value.filter(t => t.id !== id); }, ms);
    }
    async function scrollDown() { await nextTick(); if (messagesEl.value) messagesEl.value.scrollTop = messagesEl.value.scrollHeight; }

    function resetRun() {
      run.nodes = {}; run.tools = []; run.replans = []; run.llm = 0; run.elapsed = null;
    }

    function onEvent(type, data) {
      if (type === 'session') { sessionId.value = data.session_id; storage('gt_session', data.session_id); return; }
      if (type === 'answer_delta') { streaming.value += data.text; scrollDown(); return; }
      if (type === 'answer_reset') { streaming.value = data.text; return; }
      if (type === 'node_started') {
        for (const n of Object.values(run.nodes)) if (n.state === 'running') n.state = 'done';
        const n = run.nodes[data.node] || { visits: 0, ms: 0 };
        run.nodes[data.node] = { ...n, state: 'running', visits: n.visits + 1 };
      } else if (type === 'node_finished') {
        const n = run.nodes[data.node];
        if (n) { n.state = 'done'; n.ms = (n.ms || 0) + (data.elapsed_ms || 0); }
      } else if (type === 'tool_started') {
        run.tools.push({ key: `${data.step_id}-${run.tools.length}`, step_id: data.step_id, tool: data.tool, state: 'running' });
      } else if (type === 'tool_finished') {
        const t = [...run.tools].reverse().find(x => x.step_id === data.step_id && x.state === 'running');
        if (t) Object.assign(t, { state: data.ok ? 'ok' : 'fail', ok: data.ok, cache_hit: data.cache_hit,
          elapsed_ms: data.elapsed_ms, error_code: data.error_code });
      } else if (type === 'replan') {
        run.replans.push(data);
      } else if (type === 'llm_call') {
        run.llm += 1;
      } else if (type === 'run_finished') {
        run.elapsed = data.elapsed_ms;
      }
    }

    async function send(text) {
      const message = (text ?? input.value).trim();
      if (!message || busy.value) return;
      input.value = '';
      messages.value.push({ role: 'user', text: message });
      busy.value = true;
      streaming.value = '';
      resetRun();
      scrollDown();
      try {
        const res = await fetch('/api/chat/stream', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message, session_id: sessionId.value || null }),
        });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          throw new Error(body?.error?.message || `요청 실패 (${res.status})`);
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let result = null;
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let idx;
          while ((idx = buffer.indexOf('\n\n')) >= 0) {
            const block = buffer.slice(0, idx);
            buffer = buffer.slice(idx + 2);
            let event = 'message', data = '';
            for (const line of block.split('\n')) {
              if (line.startsWith('event: ')) event = line.slice(7);
              else if (line.startsWith('data: ')) data += line.slice(6);
            }
            const payload = data ? JSON.parse(data) : {};
            if (event === 'result') result = payload;
            else if (event === 'error') throw new Error(payload.message);
            else onEvent(event, payload);
          }
        }
        if (!result) throw new Error('응답이 중간에 끊겼습니다.');
        messages.value.push({ role: 'assistant', text: result.answer, result, saved: false });
      } catch (e) {
        messages.value.push({ role: 'assistant', text: `⚠ ${e.message}` });
      } finally {
        busy.value = false;
        streaming.value = '';
        scrollDown();
      }
    }

    function newSession() {
      sessionId.value = ''; storage('gt_session', null); messages.value = []; resetRun();
    }

    async function savePlan(m) {
      try {
        const r = await api('/api/plans', { method: 'POST', body: JSON.stringify(m.result.plan_suggestion) });
        m.saved = true;
        toast('계획을 저장했습니다.', 'ok');
        for (const w of r.warnings) toast(w, 'warn', 7000);
      } catch (e) { toast(e.message, 'err'); }
    }

    /* 계획 */
    async function loadPlans() {
      try { plans.value = (await api('/api/plans')).items; } catch (e) { toast(e.message, 'err'); }
    }
    const plansByDate = computed(() => {
      const groups = new Map();
      for (const p of plans.value) { if (!groups.has(p.date)) groups.set(p.date, []); groups.get(p.date).push(p); }
      return [...groups.entries()].map(([date, items]) => {
        const overlapIds = new Set();
        for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
          const a = items[i], b = items[j];
          if (toDate(a.start) < toDate(b.end) && toDate(b.start) < toDate(a.end)) { overlapIds.add(a.plan_id); overlapIds.add(b.plan_id); }
        }
        return { date, items, overlapIds, overlap: overlapIds.size > 0 };
      });
    });
    function editPlan(p) {
      planError.value = '';
      planForm.value = p
        ? { ...p, start: toLocalInput(p.start), end: toLocalInput(p.end) }
        : { title: '', date: new Date().toISOString().slice(0, 10), start: '', end: '', mode: null, summary: '', reasons: [], spot: null };
    }
    async function submitPlan() {
      const f = planForm.value;
      const body = { title: f.title, date: f.date, start: f.start, end: f.end, mode: f.mode, spot: f.spot,
        summary: f.summary || null, reasons: f.reasons || [], session_id: f.session_id || null, run_id: f.run_id || null };
      try {
        const r = f.plan_id
          ? await api(`/api/plans/${f.plan_id}`, { method: 'PUT', body: JSON.stringify(body) })
          : await api('/api/plans', { method: 'POST', body: JSON.stringify(body) });
        planForm.value = null;
        toast('저장했습니다.', 'ok');
        for (const w of r.warnings) toast(w, 'warn', 7000);
        loadPlans();
      } catch (e) { planError.value = e.message; }
    }
    const calendar = ref(null);
    async function loadCalendarStatus() {
      try { calendar.value = await api('/api/calendar/status'); } catch { calendar.value = null; }
    }
    async function addToCalendar(p) {
      p._busy = true;
      try {
        const r = await api(`/api/plans/${p.plan_id}/calendar`, { method: 'POST' });
        toast(r.already_registered ? '이미 캘린더에 등록된 계획입니다.'
          : (r.backend === 'google' ? 'Google Calendar 에 등록했습니다.' : '로컬 캘린더에 등록했습니다.'), 'ok');
        loadPlans();
      } catch (e) { toast(e.message, 'err', 7000); }
      finally { p._busy = false; }
    }
    async function deletePlan(p) {
      try { await api(`/api/plans/${p.plan_id}`, { method: 'DELETE' }); toast('삭제했습니다.'); loadPlans(); }
      catch (e) { toast(e.message, 'err'); }
    }

    /* 로그 */
    async function loadLogs() {
      const q = new URLSearchParams({ limit: '50' });
      if (logFilterSession.value && sessionId.value) q.set('session_id', sessionId.value);
      if (logFilterAnomalous.value) q.set('anomalous', 'true');
      try { logs.value = await api(`/api/logs?${q}`); } catch (e) { toast(e.message, 'err'); }
    }
    async function openLog(runId) {
      tab.value = 'logs';
      loadLogs();
      try { logDetail.value = await api(`/api/logs/${runId}`); } catch (e) { toast(e.message, 'err'); }
    }
    async function deleteLog(runId) {
      try { await api(`/api/logs/${runId}`, { method: 'DELETE' }); logDetail.value = null; toast('로그를 삭제했습니다.'); loadLogs(); }
      catch (e) { toast(e.message, 'err'); }
    }

    function openTab(id) {
      tab.value = id;
      if (id === 'plans') { loadPlans(); loadCalendarStatus(); }
      if (id === 'logs') loadLogs();
    }

    return {
      TABS, NODES, NODE_LABEL, TOOL_LABEL, AXIS, MODE, STATUS, EXAMPLES,
      tab, sessionId, messages, input, busy, streaming, messagesEl, toasts, run, plans, plansByDate, planForm, planError,
      logs, logDetail, logFilterSession, logFilterAnomalous, SEVERITY, topSeverity,
      send, newSession, savePlan, editPlan, submitPlan, deletePlan, loadLogs, openLog, deleteLog, openTab,
      calendar, addToCalendar,
      md, fmtMs, fmtDate, fmtDateTime, fmtTs, shortStep,
    };
  },
}).mount('#app');
