// autoquiz 答题助手（content script v2）
// 读答题页题目 -> 本地服务 给答案 -> 显示完整题干 + 自动勾选/提交/下一题（三个独立开关）
(() => {
  const API = 'http://127.0.0.1:8765/api/answer';
  const API_FB = 'http://127.0.0.1:8765/api/feedback';
  const CFG_KEY = 'autoquiz_cfg_v2';

  // 三个面板开关（默认全关，存 localStorage）+ 一个服务端开关
  //   select  自动勾选      submit 自动提交      next 自动下一题
  //   harvest 未命中时选A看答案：放在网页端 http://127.0.0.1:8765 的设置里，
  //           插件每次查题时随答案一起拿回来（srvHarvest），不占面板位置
  let cfg = { select: false, submit: false, next: false };
  let srvHarvest = false;   // 服务端下发的「未命中选A看答案」开关状态
  try { Object.assign(cfg, JSON.parse(localStorage.getItem(CFG_KEY) || '{}')); } catch (e) {}
  const saveCfg = () => { try { localStorage.setItem(CFG_KEY, JSON.stringify(cfg)); } catch (e) {} };

  let curStem = '';      // 已识别的题干
  let curAns = '';       // 已拿到的答案字母
  let curSrc = '';       // 答案来源
  let actedStem = '';    // 已执行过动作的题干（防重复提交）
  let fetching = false;
  let timer = null;
  let nextAt = 0;        // 上次点「下一题」的时间，防重入连点跳题
  let submitAt = 0;      // 上次点「确定」的时间，防重置后瞬间重复提交
  let tries = 0;         // 当前题提交尝试次数（提交没生效时自动重试）
  let stuckStem = '';    // 重试耗尽、已放弃的题干（避免轮询把警告文案刷掉造成闪烁）
  let curMatchId = 0;    // 题库命中记录 id（答错时服务端据此纠错）
  let reportedStem = ''; // 已上报过反馈的题干，防止重复上报
  let fbNote = '';       // 服务端反馈处理结果（已记录 / 已纠错题库 …）
  let harvestStem = '';  // 「未命中选A看答案」提交过的题干
  let harvestPick = '';  // 那次实际点了哪个字母（A 或 B）

  // ---- 整卷模式（考试页）状态 ----
  // 考试页把 100 道题全部渲染在同一页，没有逐题「确定」，也没有反馈页，
  // 最后统一「交卷」。所以需要一套完全独立的扫描 + 批量作答逻辑。
  let examQs = [];             // 扫描出的题目
  let examRun = null;          // {total, done, ok, miss, err, running}
  let examTried = null;        // 已查过的题干（Set），防止反复重查、烧 AI 额度
  let examAns = new Map();     // 题干 -> {ans, src}：重新扫描后答案不丢
  let examScanAt = 0;          // 上次扫描时间（扫描较贵，做节流）
  const EXAM_SCAN_MS = 2000;

  // 把任意文本压成单行
  const squash = s => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();

  // ---------------- DOM 读取 ----------------
  // 题库「练习页」（#/question-bank/practise-question）是另一套 DOM，必须单独认：
  //   .question-trunk-text      题干
  //   .question-options .options-item  选项（van-radio / van-checkbox，DOM 顺序即 A/B/C…）
  //   .type-label               单选 / 多选 / 判断
  //   .bottom-wrap .button      确定（未提交）→ 下一题（已提交）
  //   .answer-row-right.options 标准答案（提交后才有）
  const PRACTICE_SEL = '.question-trunk-text';
  const isPracticePage = () => !!document.querySelector(PRACTICE_SEL);
  const practiceItems = () => [...document.querySelectorAll('.question-options .options-item')];
  const getStem = () => {
    const el = document.querySelector('.tcontent') || document.querySelector(PRACTICE_SEL);
    return el ? (el.textContent || '').trim() : '';
  };
  const getTypeText = () => {
    const el = document.querySelector('.type-label') || document.querySelector('.question-type-text');
    return el ? (el.textContent || '').trim() : '';
  };
  // 有些判断题页面根本不给 A/B 选项，只有「正确 / 错误」两颗文字按钮（不是 .options-item）。
  // 这时只能按文字找：取文字恰好是这两个词、且内部没有同名子节点的那一层（最内层可点元素），
  // 避免拿到外层容器导致点了没反应。
  const judgeItems = () => {
    if (!isPracticePage() || practiceItems().length) return [];
    const root = document.querySelector('.question-content') || document.body;
    if (!root) return [];
    const out = [];
    root.querySelectorAll('div,li,label,span,button,a').forEach(el => {
      const t = (el.textContent || '').replace(/\s+/g, '');
      if (t !== '正确' && t !== '错误') return;
      if ([...el.children].some(c => (c.textContent || '').replace(/\s+/g, '') === t)) return;
      out.push(el);
    });
    return out;
  };
  const getOptions = () => {
    const opts = {};
    document.querySelectorAll('.rich.box').forEach(box => {
      const o = box.querySelector('.order');
      const t = box.querySelector('.options-text');
      const L = o ? (o.textContent || '').replace(/[^\w]/g, '').toUpperCase() : '';
      if (L && t) opts[L] = (t.textContent || '').trim();
    });
    if (!Object.keys(opts).length) {
      practiceItems().forEach((el, i) => {
        let t = (el.textContent || '').replace(/\s+/g, ' ').trim();
        t = t.replace(/^[A-J]\s*[.、．:：)）]\s*/i, '');   // 去掉行首的「A.」
        if (t) opts[String.fromCharCode(65 + i)] = t;
      });
    }
    if (!Object.keys(opts).length && judgeItems().length >= 2) {
      // 判断题文字按钮：按题库惯例 正确=A、错误=B
      opts.A = '正确';
      opts.B = '错误';
    }
    return opts;
  };
  // 本站状态机：「确定」=题目页(未提交) 「下一题」=反馈页(已提交)
  const btnEl = () => document.querySelector('.next-btn');
  const btnText = () => { const b = btnEl(); return b ? (b.textContent || '').trim() : ''; };
  // 练习页底部那颗按钮（整页只有一颗 div.button）：未提交时「确定」，交卷后变「下一题」。
  // 它不在 .next-btn 里，所以要单独读
  const pracBtnText = () => {
    const els = [...document.querySelectorAll('.bottom-wrap .button')];
    const txt = el => (el.textContent || '').trim();
    const hit = els.find(el => NEXT_WORDS.concat(SUBMIT_WORDS).some(w => txt(el).includes(w)));
    return hit ? txt(hit) : (els.length ? txt(els[0]) : '');
  };
  const NEXT_WORDS = ['下一题', '继续', '下一步', '完成'];
  // 注意：故意不含「交卷」—— 万一被当成提交按钮点下去，整场考试就结束了
  const SUBMIT_WORDS = ['确定', '提交', '提交答案', '确认'];
  // 答案值是否已经渲染出来（只有反馈页才有）
  function ansShown() {
    for (const sel of ['.answer-correct', '.answer-my', '.answer-mine', '.answer-user',
                       '.answer-row-right.options']) {
      const e = document.querySelector(sel);
      if (e && norm(e.textContent || '')) return true;
    }
    // 练习页的答案区类名和考试页不一样（实测是「正确答案：」「试题解析：」纯文字块），
    // 类名靠不住就按页面文字判定：出现「正确答案：」就说明已经交过卷了
    return /正确答案\s*[:：]/.test(pageText());
  }
  // 反馈页判定。踩过两次坑，这里是最终逻辑：
  //   坑1 只看按钮文字 → 反馈页刚打开时按钮仍是置灰的「确定」，被当成题目页
  //   坑2 只看 URL    → 在反馈页按 F5 后 hash 会残留在 postAnswerPage，而页面其实
  //                      已经回到题目页；此时永远判为「已作答」，插件彻底不干活
  // 结论：**URL 完全不能作为判据**（它正是坑2 的来源）。只认页面上确凿的证据：
  //   ① 答案值已经渲染出来   ② 按钮文字已经变成「下一题」
  // 两个都没有时按题目页处理 —— 宁可多做一次（有 actedStem 兜底，不会重复提交），
  // 也不要像坑2 那样彻底停摆。页面一旦渲染完，下个 tick 会自动切回反馈页分支。
  const isFeedback = () => {
    // 练习页有自己的一套状态机：底部按钮「确定」=题目页，「下一题」=已交卷。
    // 先把这条最可靠的判据用掉，避免被别的文字干扰
    if (isPracticePage()) {
      const pt = pracBtnText();
      if (pt && NEXT_WORDS.some(w => pt.includes(w))) return true;
      if (pt && SUBMIT_WORDS.some(w => pt === w)) return ansShown();  // 还是「确定」→ 看答案区有没有出来
    }
    if (ansShown()) return true;
    const t = btnText();
    return !!(t && NEXT_WORDS.some(w => t.includes(w)));
  };
  // 从一段文字里取出答案：优先字母，其次 正确/错误
  function norm(s) {
    const L = [...new Set((String(s || '').match(/[A-J]/g) || []))];
    if (L.length) return L.join('');
    if (/正确/.test(s)) return '正确';
    if (/错误/.test(s)) return '错误';
    return '';
  }
  // 页面可见文字。练习页答案区的类名不固定（实测不是 .answer-row-*），只能靠文字兜底。
  // ★ 必须排除我们自己的面板：面板上会显示「正确答案：A」，否则永远被判定为「已作答」，
  //   点了下一题进入新题、面板还写着旧答案时就会原地卡死（本次踩的坑）。
  //   做法：读取期间把面板临时 display:none（同步完成，不会真的闪一下），读完原样恢复。
  // 一个 tick 里会反复问“答案出来了吗”，innerText 会强制重排，所以缓存 250ms
  let _ptCache = { t: '', at: 0 };
  function pageText() {
    const now = Date.now();
    if (now - _ptCache.at < 250) return _ptCache.t;
    if (!document.body) return '';
    let prev = null;
    if (panelEl && document.body.contains(panelEl)) {
      prev = panelEl.style.display;
      panelEl.style.display = 'none';
    }
    let t = '';
    try { t = document.body.innerText || ''; } finally {
      if (prev !== null) panelEl.style.display = prev;
    }
    _ptCache = { t: t, at: now };
    return t;
  }
  // 从「标签 + 值」的纯文字里取答案：「正确答案：A」「我的答案：B」
  function textAnswer(word) {
    const m = pageText().match(new RegExp(word + '\\s*[:：]?\\s*([A-H]{1,8}|正确|错误)'));
    return m ? norm(m[1]) : '';
  }
  // 读取某个标签对应的值。本站结构是：值在标签的下一个兄弟元素里
  //   <span class="answer-label">正确答案</span><span class="answer-correct">A</span>
  function labelValue(word) {
    // 练习页没有 .answer-label：一行一个 .question-answer-row，左标签 + 右值
    for (const row of document.querySelectorAll('.question-answer-row')) {
      const left = row.querySelector('.answer-row-left');
      if (!left || !(left.textContent || '').includes(word)) continue;
      const right = row.querySelector('.answer-row-right');
      const v = right ? norm(right.textContent || '') : '';
      if (v) return v;
    }
    for (const e of document.querySelectorAll('.answer-label')) {
      if (!(e.textContent || '').includes(word)) continue;
      let sib = e.nextElementSibling;
      while (sib) {
        const v = norm((sib.textContent || '').trim());
        if (v) return v;
        sib = sib.nextElementSibling;
      }
      // 退回：从父元素整段文字里截取该标签之后、下一个标签之前的部分
      const p = e.parentElement;
      if (p) {
        const cut = new RegExp(['正确答案', '我的答案', '你的答案'].filter(w => w !== word).join('|'));
        const seg = (p.textContent || '').split(word)[1];
        if (seg) {
          const v = norm(seg.split(cut)[0]);
          if (v) return v;
        }
      }
    }
    return '';
  }
  const readCorrect = () => labelValue('正确答案') || textAnswer('正确答案');
  const readMine = () => labelValue('我的答案') || textAnswer('我的答案');
  const qtype = s => /多选|多项|多选题/.test(s) ? 'multi'
    : /判断|对错/.test(s) ? 'judge'
    : /单选|单项/.test(s) ? 'single' : 'unknown';

  // ---------------- 动作 ----------------
  function findBox(letter) {
    const box = [...document.querySelectorAll('.rich.box')].find(b => {
      const o = b.querySelector('.order');
      return o && (o.textContent || '').trim().toUpperCase().startsWith(letter);
    });
    if (box) return box;
    // 练习页：.options-item 按 DOM 顺序就是 A/B/C…
    const items = practiceItems();
    const idx = letter.charCodeAt(0) - 65;
    if (idx >= 0 && idx < items.length) return items[idx];
    // 判断题没有选项 DOM、只有「正确 / 错误」两颗文字按钮
    const want = letter.toUpperCase() === 'B' ? '错误' : '正确';
    return judgeItems().find(el => (el.textContent || '').replace(/\s+/g, '') === want) || null;
  }
  // 本站真实结构：input 是 .rich.box 的*兄弟*，不是后代 ——
  //   <div class="radio-view form-view box">
  //     <input type="radio">
  //     <label for="..."><div class="rich box">…</div></label>
  //   </div>
  // 所以必须往上找到「选项行」再找 input，否则 box.querySelector('input') 永远是 null，
  // “是否已选中”的判断会失效（提交重试就变成了空转）。
  function optionRow(box) {
    let el = box;
    for (let i = 0; i < 4 && el; i++) {
      if (el.querySelector && el.querySelector('input[type=radio], input[type=checkbox]')) return el;
      el = el.parentElement;
    }
    return box;
  }
  function clickDeep(box) {
    // 练习页：van-radio / van-checkbox 的根节点本身就是整行可点区域，没有 label/input
    if (box.classList && box.classList.contains('options-item')) { box.click(); return true; }
    // 优先点 label/真实控件：点击 label 会被浏览器转发给它关联的 input，最稳
    const row = optionRow(box);
    const tgt = row.querySelector('label')
      || row.querySelector('input[type=radio], input[type=checkbox]')
      || row.querySelector('.order')
      || row.querySelector('.options-text')
      || box;
    tgt.click();
    return true;
  }
  // 只在“尚未选中”时才点：重试时若盲点，多选会把已勾的项取消掉
  // 是否已选中：老答题页有真实 input；练习页的 van-radio / van-checkbox 没有 input，
  // 只能用 aria-checked 或 van-radio--checked 类名判断 —— 多选重试时靠它避免把已勾的点掉
  function isChecked(el) {
    if (!el) return false;
    const inp = el.querySelector('input[type=radio], input[type=checkbox]');
    if (inp) return !!inp.checked;
    if (el.getAttribute && el.getAttribute('aria-checked') === 'true') return true;
    return /van-(radio|checkbox)--checked/.test(String(el.className || ''));
  }
  function clickOption(letter, verifyOnly) {
    const box = findBox(letter);
    if (!box) return false;
    const row = optionRow(box);
    if (isChecked(row)) return true;
    if (verifyOnly) return true;   // 判断不出是否已选中时，重试不重复点
    return clickDeep(box);
  }
  // 置灰/禁用的按钮不能点：点了没反应，却会被当成“已提交”
  const isDead = el => {
    if (!el) return true;
    if (el.disabled) return true;
    if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return true;
    return /disabl/i.test(String(el.className || ''));
  };
  function findBtn(words) {
    const t = el => (el.textContent || '').trim();
    const hit = el => { const s = t(el); return s.length <= 8 && words.some(w => s === w || s.includes(w)); };
    // 1) 本站按钮固定为 .next-btn，「确定」与「下一题」是同一个元素、只换文字。
    //    置灰的（disable-btn）不能点 —— 那是「还不能提交/还不能翻页」的意思。
    const site = [...document.querySelectorAll('.next-btn')].filter(hit);
    const live = site.find(el => !isDead(el));
    if (live) return live;
    if (site.length) return null;          // 只有置灰的，宁可不动
    // 1.5) 练习页：整个底部只有一颗 div.button，未提交时写「确定」、提交后换「下一题」
    const pr = [...document.querySelectorAll('.bottom-wrap .button')].filter(hit);
    const prLive = pr.find(el => !isDead(el));
    if (prLive) return prLive;
    // 2) 兜底：按文字找，取“最内层”元素（避免点到外层容器导致 click 不生效）
    const cands = [...document.querySelectorAll('button, a, span, div, [class*=btn], [class*=button]')]
      .filter(hit);
    const inner = cands.filter(el => !cands.some(o => o !== el && el.contains(o)));
    return inner.find(el => !isDead(el)) || null;
  }
  const clickSubmit = () => { const b = findBtn(SUBMIT_WORDS); if (b) { b.click(); return true; } return false; };
  const clickNext = () => { const b = findBtn(NEXT_WORDS); if (b) { b.click(); return true; } return false; };

  // ---------------- 面板（固定尺寸，避免伸缩闪烁）----------------
  let panelEl = null;
  let panelMin = false;              // 是否已最小化（收成一条小胶囊）
  try { panelMin = localStorage.getItem('autoquiz_min') === '1'; } catch (e) {}

  // 最小化只改尺寸和显隐，不改内容 —— 这样 body 的渲染逻辑完全不受影响
  function applyMin() {
    if (!panelEl) return;
    const b = panelEl.querySelector('#aq-body');
    const t = panelEl.querySelector('#aq-toggles');
    const r = panelEl.querySelector('#aq-refreshrow');
    const btn = panelEl.querySelector('#aq-min');
    if (panelMin) {
      panelEl.style.width = 'auto';
      panelEl.style.height = 'auto';
      panelEl.style.padding = '5px 10px';
      panelEl.style.cursor = 'pointer';
      if (b) b.style.display = 'none';
      if (t) t.style.display = 'none';
      if (r) r.style.display = 'none';
      if (btn) { btn.textContent = '▢'; btn.title = '展开'; }
      panelEl.title = '点击展开 autoquiz 面板';
    } else {
      panelEl.style.width = '420px';
      panelEl.style.height = '340px';
      panelEl.style.padding = '12px 14px';
      panelEl.style.cursor = '';
      if (b) b.style.display = '';
      if (t) t.style.display = 'flex';
      if (r) r.style.display = '';
      if (btn) { btn.textContent = '—'; btn.title = '最小化'; }
      panelEl.title = '';
    }
  }

  function setMin(v) {
    panelMin = !!v;
    try { localStorage.setItem('autoquiz_min', panelMin ? '1' : '0'); } catch (e) {}
    applyMin();
  }

  function panel() {
    if (panelEl) return panelEl;
    panelEl = document.createElement('div');
    panelEl.id = 'autoquiz-panel';
    panelEl.style.cssText = 'position:fixed;top:12px;right:12px;z-index:999999;background:#0f1622;'
      + 'border:1px solid #1f2b3d;border-radius:10px;padding:12px 14px;color:#d7e2f0;'
      + 'font:13px/1.55 "Microsoft YaHei",sans-serif;'
      + 'width:420px;height:340px;box-sizing:border-box;display:flex;flex-direction:column;'
      + 'box-shadow:0 6px 24px rgba(0,0,0,.55)';
    panelEl.innerHTML = `
      <div id="aq-head" style="color:#3dd6f5;font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:8px;flex:none">
        <span>autoquiz <span id="aq-ver" style="color:#7c8aa0;font-weight:400;font-size:11px">v1.3.6</span></span>
        <span style="display:flex;align-items:center;gap:8px">
          <span id="aq-state" style="color:#7c8aa0;font-weight:400;font-size:11px;white-space:nowrap"></span>
          <span id="aq-min" title="最小化" style="cursor:pointer;color:#7c8aa0;font-weight:700;font-size:14px;line-height:1;padding:0 4px;user-select:none">—</span>
        </span>
      </div>
      <div id="aq-body" style="flex:1;min-height:0;overflow:auto;margin:6px 0"></div>
      <div id="aq-toggles" style="display:flex;gap:6px;font-size:12px;flex:none">
        <label style="flex:1;text-align:center;border:1px solid #1f2b3d;border-radius:6px;padding:4px;cursor:pointer">
          <input type="checkbox" id="aq-select"> 自动勾选</label>
        <label style="flex:1;text-align:center;border:1px solid #1f2b3d;border-radius:6px;padding:4px;cursor:pointer">
          <input type="checkbox" id="aq-submit"> 自动提交</label>
        <label style="flex:1;text-align:center;border:1px solid #1f2b3d;border-radius:6px;padding:4px;cursor:pointer">
          <input type="checkbox" id="aq-next"> 自动下一题</label>
      </div>
      <div id="aq-refreshrow" style="font-size:12px;flex:none;margin-top:6px">
        <button id="aq-refresh" style="width:100%;background:#1c2836;color:#3dd6f5;border:1px solid #1f2b3d;border-radius:6px;padding:6px;cursor:pointer">
          ⟳ 重置并重新识别</button>
      </div>`;
    document.body.appendChild(panelEl);
    // 最小化按钮：点它切换
    panelEl.querySelector('#aq-min').onclick = (e) => {
      e.stopPropagation();
      setMin(!panelMin);
    };
    // 收起状态下点整条胶囊任意位置都能展开
    panelEl.onclick = () => { if (panelMin) setMin(false); };
    const bind = (id, key) => {
      const el = panelEl.querySelector(id);
      el.checked = cfg[key];
      el.onchange = () => { cfg[key] = el.checked; saveCfg(); actedStem = ''; schedule(50); };
    };
    bind('#aq-select', 'select'); bind('#aq-submit', 'submit'); bind('#aq-next', 'next');
    panelEl.querySelector('#aq-refresh').onclick = () => {   // 强制重置：重新识别当前题，并按开关重做一次
      if (isExamPaper()) {          // 整卷模式下 = 清空已查记录，再扫一遍并重新作答
        examTried = new Set();
        examScanAt = 0;
        examRun = null;
        setState('重新扫描…'); setBody('扫描中…');
        schedule(0);
        return;
      }
      curStem = ''; curAns = ''; actedStem = ''; nextAt = 0; tries = 0; stuckStem = '';
      setState('已重置，重新识别…'); setBody('识别中…');
      schedule(0);
    };
    applyMin();          // 恢复上次的最小化状态
    return panelEl;
  }
  const setBody = h => {
    const b = document.getElementById('aq-body');
    if (b && b.dataset.h !== h) { b.innerHTML = h; b.dataset.h = h; }   // 内容不变就不重绘，避免闪烁
  };
  const setState = h => {
    const b = document.getElementById('aq-state');
    if (b && b.textContent !== h) b.textContent = h;
  };
  const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function showAnswer(stem, ans, source) {
    setBody('<div style="margin-bottom:5px">答案：<b style="color:#2ee6a8;font-size:16px">' + (ans || '(无)') + '</b>'
      + ' <span style="color:#7c8aa0;font-size:11px">' + (source === 'bank' ? '题库' : esc(source || '')) + '</span></div>'
      + '<div style="color:#9fb0c6;font-size:12px;white-space:pre-wrap;word-break:break-all">' + esc(stem) + '</div>');
  }

  // ---------------- 整卷模式（考试页）----------------
  // 实测结构：
  //   .sub-topic                     一道题
  //     .sub-title-content > span    题干（直接子 span，不含 .q-type-box）
  //     .q-type                      题型，如「多选题 (2分)」「单选题」「判断题」
  //     .sub-item                    一个选项（内含 input[type=radio|checkbox]）
  //       .sub-item-value            选项文字（不含字母）
  const isExamPaper = () => !!document.querySelector('.sub-topic');

  function examQtype(t) {
    if (/多选/.test(t)) return 'multi';
    if (/判断/.test(t)) return 'judge';
    if (/单选/.test(t)) return 'single';
    return 'unknown';
  }

  function scanExam() {
    const out = [];
    document.querySelectorAll('.sub-topic').forEach((box, qi) => {
      const stemEl = box.querySelector('.sub-title-content > span')
        || box.querySelector('.sub-title-content span');
      const typeEl = box.querySelector('.q-type');
      const els = [], opts = {};
      // 字母按出现顺序推（第 1 个 = A）——比从文字里解析字母稳得多
      box.querySelectorAll('.sub-item').forEach((it, i) => {
        const L = String.fromCharCode(65 + i);
        const v = it.querySelector('.sub-item-value');
        opts[L] = v ? squash(v.textContent)
                    : squash(it.textContent).replace(/^\s*[A-Ja-j]\s*[\.．、:：\)）\-]\s*/, '');
        els.push({ letter: L, el: it, input: it.querySelector('input[type=radio], input[type=checkbox]') });
      });
      out.push({
        qi, box,
        stem: stemEl ? squash(stemEl.textContent) : '',
        type: typeEl ? squash(typeEl.textContent) : '',
        opts, els,
        answered: els.some(o => o.input && o.input.checked),
      });
    });
    return out;
  }

  function clickExamOption(o) {
    if (o.input && o.input.checked) return true;   // 已选中就别动，多选重试时会取消
    const tgt = o.el.querySelector('label') || o.input || o.el;
    try { tgt.click(); return true; } catch (e) { return false; }
  }

  async function answerExamOne(q) {
    if (!q.stem) { q.state = 'nostem'; return; }
    // 答案按题干缓存：重新扫描后对象是新的，但答案不该丢
    const hit = examAns.get(q.stem);
    if (hit) { q.ans = hit.ans; q.src = hit.src; }
    if (!q.ans) {
      const url = `${API}?q=${encodeURIComponent(q.stem)}` +
        `&opts=${encodeURIComponent(JSON.stringify(q.opts))}&type=${examQtype(q.type)}`;
      try {
        const r = await (await fetch(url)).json();
        let ans = String(r.answer || '').toUpperCase().replace(/[^A-J]/g, '');
        q.src = r.source || '';
        if (!ans) {
          q.state = 'miss';
          examAns.set(q.stem, { ans: '', src: q.src, miss: true });   // 未查到也要记，否则会被反复重查
          return;
        }
        // 单选/判断题只能有一个答案。若拿到多个字母，连点会互相抵消（radio 互斥），
        // 最后留下的不见得对；这里只取第一个。以 DOM 上是不是 checkbox 为准，比看文字可靠。
        const isMulti = /多选/.test(q.type) || q.els.some(o => o.input && o.input.type === 'checkbox');
        if (!isMulti) ans = ans[0];
        q.ans = ans;
        examAns.set(q.stem, { ans: ans, src: q.src });
      } catch (e) {
        q.state = 'error';
        return;
      }
    }
    // 开关关着时只显示答案，一次点击都不做
    if (!cfg.select) { q.state = 'shown'; return; }
    let ok = true;
    for (const L of q.ans) {
      const o = q.els.find(x => x.letter === L);
      if (!o) { ok = false; continue; }
      if (!clickExamOption(o)) ok = false;
    }
    q.state = ok ? 'done' : 'partial';
  }

  // ★ 关键：每次重新扫描后，必须把缓存里的答案回填到新的题目对象上。
  // 踩过的坑：原来只在 answerExamOne() 里读缓存，而它只会被「还没查过的题」调用；
  // 于是扫描 2 秒后刷新 examQs，q.ans 变空 → 标记被移除 → 而 examTried 又拦住了重查
  // → 答案永久消失（现象就是「答案显示一下就没了」）。
  function hydrateExam() {
    for (const q of examQs) {
      if (!q.stem) continue;
      const hit = examAns.get(q.stem);
      if (!hit) continue;
      if (hit.miss) { q.state = 'miss'; continue; }
      q.ans = hit.ans;
      q.src = hit.src;
      if (!q.state || q.state === 'miss') q.state = q.answered ? 'done' : 'shown';
    }
  }

  // 徽标里的选项文字：「答案 B 6个月」。选项整句太长会把题干挤换行，所以按 20 字截断，
  // 完整内容挂到 title 上，鼠标悬停可见
  const ANS_TEXT_MAX = 20;
  function optText(q, L) {
    const t = q.opts && q.opts[L];
    return t ? String(t).replace(/\s+/g, ' ').trim() : '';
  }
  function ansFullText(q) {
    return [...(q.ans || '')].map(L => optText(q, L)).filter(Boolean).join('、');
  }
  function ansText(q) {
    const parts = [...(q.ans || '')].map(L => optText(q, L)).filter(Boolean);
    if (!parts.length) return '';
    return ' ' + parts.map(t => (t.length > ANS_TEXT_MAX ? t.slice(0, ANS_TEXT_MAX) + '…' : t)).join('、');
  }

  // 把答案标在每道题旁边（开关关着时这就是唯一用途）
  function paintExamAnswers() {
    for (const q of examQs) {
      // 页面被 Vue 重渲染时可能把标记冲掉，所以每轮都按需补回
      const title = q.box && q.box.isConnected
        ? q.box.querySelector('.sub-title') : null;
      if (!title) continue;
      let b = title.querySelector('.aq-ans-badge');
      const show = q.ans || q.state === 'miss';
      if (!show) { if (b) b.remove(); continue; }
      if (!b) {
        b = document.createElement('span');
        b.className = 'aq-ans-badge';
        b.style.cssText = 'margin-left:10px;padding:1px 9px;border-radius:4px;'
          + 'background:#0f1622;color:#2ee6a8;border:1px solid #24503f;'
          + 'font:13px/1.8 "Microsoft YaHei",sans-serif;white-space:nowrap;vertical-align:middle';
        title.appendChild(b);
      }
      const txt = q.ans ? ('答案 ' + q.ans + ansText(q)) : '未查到';
      if (b.textContent !== txt) b.textContent = txt;
      b.style.color = q.ans ? '#2ee6a8' : '#ffb84f';
      const full = q.ans ? ansFullText(q) : '';
      if ((b.title || '') !== full) b.title = full;
    }
  }

  async function runExamBatch() {
    if (examRun && examRun.running) return;
    if (!examTried) examTried = new Set();
    // 开关关着也要查：这正是「只显示答案」模式
    const todo = examQs.filter(q => q.stem && !q.ans && q.state !== 'miss' && !examTried.has(q.stem));
    if (!todo.length) return;
    examRun = { total: todo.length, done: 0, ok: 0, miss: 0, err: 0, running: true };
    let i = 0;
    const worker = async () => {
      while (i < todo.length) {
        const q = todo[i++];
        examTried.add(q.stem);
        await answerExamOne(q);
        examRun.done++;
        if (q.state === 'done') examRun.ok++;
        else if (q.state === 'miss') examRun.miss++;
        else if (q.state === 'shown') examRun.ok++;
        else examRun.err++;
        paintExamAnswers();
        renderExam();
      }
    };
    // 3 路并发：题库命中是毫秒级，只有陌生题才真的等 AI
    await Promise.all([worker(), worker(), worker()]);
    examRun.running = false;
    paintExamAnswers();
    renderExam();
  }

  function renderExam() {
    const n = examQs.length;
    if (!examRun) examRun = { total: 0, done: 0, ok: 0, miss: 0, err: 0, running: false };
    const answered = examQs.filter(q => q.els.some(o => o.input && o.input.checked)).length;
    const shown = examQs.filter(q => q.ans).length;
    const miss = examQs.filter(q => q.state === 'miss').length;
    const r = examRun;
    let h = `<div>共 <b style="color:#3dd6f5">${n}</b> 题　`
      + `已查出 <b style="color:#2ee6a8;font-size:16px">${shown}</b>`
      + (miss ? `　<span style="color:#ffb84f">未查到 ${miss}</span>` : '') + '</div>';
    if (r.running) {
      h += `<div style="color:#ffb84f;margin-top:4px">查询中… ${r.done} / ${r.total}</div>`;
    }
    if (cfg.select) {
      h += `<div style="color:#ffb84f;font-size:12px;margin-top:4px">自动勾选已开：已勾 ${answered} / ${n}</div>`;
    } else {
      h += `<div style="color:#2ee6a8;font-size:12px;margin-top:4px">只显示模式：答案标在每题旁边，`
        + `请自己点选（不会替你点任何东西）</div>`;
    }
    h += `<div style="color:#7c8aa0;font-size:12px;margin-top:4px">题库命中秒回；陌生题走 AI，每题约 2~10 秒</div>`;
    h += `<div style="color:#ff5c6c;font-size:12px;margin-top:4px">「交卷」不会自动点 —— 自己确认后再交</div>`;
    setBody(h);
    setState(cfg.select ? `${answered}/${n}` : `已显示 ${shown}/${n}`);
  }

  // ---------------- 主流程 ----------------
  async function tick() {
    panel();

    // ---- 整卷模式（考试页）：100 题全在同一页，走完全独立的一套逻辑 ----
    if (isExamPaper()) {
      if (Date.now() - examScanAt > EXAM_SCAN_MS) {
        examScanAt = Date.now();
        examQs = scanExam();
        hydrateExam();          // ★ 必须紧跟扫描：否则答案会在下次扫描后消失
      }
      // 开关关着也查答案并标在题目旁（「只显示答案」模式）；开着才额外自动勾选
      if (!fetching) runExamBatch();
      paintExamAnswers();
      renderExam();
      return;
    }

    const stem = getStem();

    // 反馈页：已作答（先判反馈页，反馈页可能没有 .tcontent）
    if (isFeedback()) {
      setState('已作答');
      const qStem = stem || curStem;
      const truth = readCorrect();
      const mine = readMine()
        || (qStem && qStem === harvestStem ? harvestPick : '')   // 选A看答案那题：用实际点的字母兜底
        || (cfg.select ? curAns : '');
      const ok = (mine && truth) ? (mine === truth) : null;

      // 上报一次：发射即忘，绝不 await，不阻塞下面的「下一题」
      if (truth && qStem && qStem !== reportedStem) {
        reportedStem = qStem;
        fetch(API_FB, {
          method: 'POST',
          // 故意用 text/plain：application/json 属于非简单请求，会先发 OPTIONS 预检
          headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
          body: JSON.stringify({
            q: qStem, truth, mine, given: curAns, source: curSrc,
            // 带上选项：判断题的「正确答案」在页面上是「正确 / 错误」文字，
            // 服务端要靠选项文字把它折算成 A/B，否则会原样存进题库
            opts: getOptions(),
            match_id: curMatchId, qtype: qtype(getTypeText() + ' ' + qStem), correct: ok
          })
        }).then(r => r.json())
          .then(d => { if (d && d.action) { fbNote = d.action; schedule(0); } })
          .catch(() => { fbNote = '记录失败(服务未连)'; schedule(0); });
      }

      let body = '<div>本题已作答'
        + (ok === true ? '　<b style="color:#2ee6a8">✓ 答对</b>'
          : ok === false ? '　<b style="color:#ff5c6c">✗ 答错</b>' : '')
        + (truth ? '　正确答案：<b style="color:#2ee6a8;font-size:15px">' + esc(truth) + '</b>' : '') + '</div>';
      if (ok === false && mine) body += '<div style="color:#9fb0c6;font-size:12px">你选了 ' + esc(mine) + '</div>';
      if (fbNote) body += '<div style="color:#3dd6f5;font-size:12px">' + esc(fbNote) + '</div>';
      if (cfg.next) {
        if (Date.now() - nextAt < 2500) body += '<div style="color:#7c8aa0">已点「下一题」，等待切换…</div>';
        else if (clickNext()) { nextAt = Date.now(); curStem = ''; actedStem = ''; body += '<div style="color:#ffb84f">已点「下一题」</div>'; }
        else {
          body += '<div style="color:#ffb84f">按钮还是置灰的，正在等它变成「下一题」…</div>';
          if (!truth) {
            // 反馈页却读不到正确答案：多半是在反馈页按了 F5，平台把答案数据丢了
            body += '<div style="color:#7c8aa0;font-size:12px">读不到正确答案 —— 可能是在这页按过 F5，'
              + '平台把答案数据丢了。点一下页面上的「下一题」或返回题目列表即可继续。</div>';
          }
        }
      } else {
        body += '<div style="color:#7c8aa0">开启「自动下一题」可自动翻页</div>';
      }
      setBody(body);
      return;
    }

    if (!stem) { setState('无题目'); setBody('<span style="color:#7c8aa0">未找到题目（不在答题页？）</span>'); return; }

    // 题目页：题干变了才重新请求（治闪烁）
    if (stem !== curStem) {
      curStem = stem; curAns = ''; actedStem = ''; nextAt = 0; tries = 0; stuckStem = '';
      curMatchId = 0; fbNote = ''; reportedStem = '';
      setState('识别中…'); setBody('识别中…');
      fetching = true;
      try {
        const opts = getOptions();
        const typ = qtype(getTypeText() + ' ' + stem);
        const url = `${API}?q=${encodeURIComponent(stem)}&opts=${encodeURIComponent(JSON.stringify(opts))}&type=${typ}`;
        const r = await (await fetch(url)).json();
        curAns = (r.answer || '').toUpperCase().replace(/[^A-J]/g, '');
        curSrc = r.source || '';
        curMatchId = r.match_id || 0;
        srvHarvest = !!r.harvest;   // 开关状态跟答案一起下发，面板上不再放这个开关
        showAnswer(stem, r.answer, r.source);
      } catch (e) {
        setState('服务未连接'); setBody('<span style="color:#ff5c6c">本地服务未连接</span>，请先启动 启动服务.bat');
        fetching = false; return;
      }
      fetching = false;
    } else if (stem !== stuckStem) {
      showAnswer(stem, curAns, curSrc);
    }

    // ---- 未命中 + 「选A看答案」（练习页专用）----
    // 题库没有这题、又不想花 AI 的钱时：主动点 A 提交，让平台把「正确答案」亮出来，
    // 反馈页那一步会把答案连同这道题一起记进题库 —— 牺牲这道题的正确率，换一条永久答案。
    if (!curAns && srvHarvest && isPracticePage() && tries < 3) {
      if (stem !== actedStem) {
        actedStem = stem;
        tries = 0;
        submitAt = Date.now();
        // 优先点 A；万一页面没有 A（极少见），退而点 B
        let pick = '';
        if (clickOption('A', false)) pick = 'A';
        else if (clickOption('B', false)) pick = 'B';
        harvestStem = stem; harvestPick = pick;
        const atStem = stem;
        setTimeout(() => {
          if (getStem() !== atStem) return;   // 已经切题了就别误点
          clickSubmit();
        }, 500);
        setState(pick ? ('未命中·已选' + pick + '提交') : '未命中·勾选失败');
        setBody('<div style="color:#ffb84f">题库里没有这道题，已按「未命中选A看答案」提交，'
          + '等平台把正确答案亮出来，我再把它记进题库。</div>');
      } else if (Date.now() - submitAt > 3000) {
        tries++;
        submitAt = Date.now();
        clickSubmit();
        setState('未命中·重试提交 ' + tries);
      }
      return;
    }

    // ---- 执行动作 ----
    if (curAns && (cfg.select || cfg.submit)) {
      const isNew = stem !== actedStem;
      // 已点过「确定」却迟迟没进反馈页 => 平台没接受提交，自动重试（最多 3 次）
      const retry = !isNew && cfg.submit && Date.now() - submitAt > 2500 && tries < 3;
      if (isNew) { tries = 0; actedStem = stem; }
      if (isNew || retry) {
        tries++;
        const done = [];
        if (cfg.select) {
          let ok = true;
          for (const L of curAns) if (!clickOption(L, tries > 1)) ok = false;
          done.push(ok ? '已勾选 ' + curAns : '勾选失败');
        }
        if (cfg.submit) {
          submitAt = Date.now();          // 先记账，免得 1.5s 轮询在下面这 500ms 延时里重复触发
          const n = tries, atStem = stem;
          // 关键：勾选后停一下再提交。同一帧内连点，平台多半还没把选中状态写进数据模型，会被校验拦下
          setTimeout(() => {
            if (getStem() !== atStem) return;   // 页面已切走（进下一题了），别误点新题的「确定」
            clickSubmit();
            setState('已提交' + (n > 1 ? '（第 ' + n + ' 次尝试）' : ''));
          }, 500);
          done.push(tries > 1 ? '重新提交（第 ' + tries + ' 次）' : '已提交');
        }
        setState(done.join(' / '));
      } else if (tries >= 3 && Date.now() - submitAt > 3000) {
        stuckStem = stem;
        setState('提交未生效 × 3');
        setBody('<div style="color:#ff5c6c">点了「确定」3 次但平台没进反馈页。</div>'
          + '<div style="color:#7c8aa0;font-size:12px">可能是选项没选中，或平台弹了提示框。请手动看一下页面，再按下方「重置并重新识别」。</div>');
      }
    } else if (!cfg.select && !cfg.submit) {
      setState('仅显示');
    }
  }

  function schedule(delay) {
    clearTimeout(timer);
    timer = setTimeout(tick, delay === undefined ? 500 : delay);
  }

  // 页面变动 -> 重新识别；但忽略“面板自身”的变动（治闪烁）
  const obs = new MutationObserver(muts => {
    if (panelEl && muts.every(m => panelEl.contains(m.target))) return;
    schedule();
  });
  obs.observe(document.documentElement, { childList: true, subtree: true });

  // 首次 + 兜底轮询（应对纯 JS 切题、无 DOM 变动的情况）
  setTimeout(tick, 600);
  setInterval(() => {
    if (fetching) return;
    // 整卷模式：批量作答进行中就别再打扰；空闲时低频刷新一下面板数字
    if (isExamPaper()) {
      if (!(examRun && examRun.running)) schedule(0);
      return;
    }
    if (isFeedback()) {                       // 反馈页兜底：确保会去点「下一题」
      if (cfg.next && Date.now() - nextAt > 2500) schedule(0);
      return;
    }
    if (cfg.select || cfg.submit) schedule(0);
    else if (getStem() && getStem() !== curStem) schedule(0);
  }, 1500);
})();
